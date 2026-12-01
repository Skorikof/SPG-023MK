# -*- coding: utf-8 -*-
import statistics
from collections import deque
import time
from PySide6.QtCore import QObject, Signal, QTimer

from config import config
from scripts.logger import my_logger
from scripts.test_obj import DataTest
from scripts.parser.parser import ParserSPG023MK
from scripts.data_calculation import CalcData
from scripts.calc_graph.calc_graph_values import CalcGraphValue
from scripts.reader import Reader
from scripts.writer import Writer
from scripts.archive_saver import WriterArch
from scripts.buffer_dump import dump
from scripts.yellow_button import YellowButton
from scripts.controller.stages import Stage, TypeTest, ColorLampConv
from scripts.modbus.client import Client
from scripts.modbus.registers import REG_STATE_WORD, REG_EMERGENCY_FORCE
from scripts.freq_ctrl.freq_control import FreqControl

from scripts.controller.cycle_collector import CycleCollector, PhaseState, Mode


class ModelSignals(QObject):
    stbar_msg = Signal(str)

    test_launch = Signal(bool)
    # нажатие жёлтой кнопки на стенде (что оно значит - решает окно по текущему состоянию)
    yellow_pressed = Signal()
    save_koef_force = Signal(str)
    
    connect_ctrl = Signal()
    read_finish = Signal()
    
    win_set_update = Signal(str)
    update_lab_graph = Signal(object)
    update_conv_graph = Signal(object)
    update_temper_graph = Signal(object)
    
    conv_result_lamp = Signal(str, object)
    set_stage = Signal(object)
    set_next_stage = Signal(object)


class Model:
    # Биты слова состояния 0x2003, которые выставляет только ПК: 0 - буфер, 1 - красная, 2 - зелёная лампа
    COMMANDED_BITS = (0, 1, 2)

    def __init__(self):
        self._init_variables()
        self._init_flags()

        self._start_param_model()

    def _tune_cycle_collector_for_speed(self):
        """Tune CycleCollector parameters for current speed/stroke.
        At high speeds with short stroke, the half-cycle time can drop below the
        fixed gate (default 0.2s) and the collector starts missing turns, which
        looks like doubled loops on the force-displacement graph.
        """
        try:
            amort = self.data_test.amort
            hod = int(amort.hod) if amort and amort.hod else 120
            speed = float(self.data_test.speed_test) if self.data_test.speed_test else None
            if not speed or speed <= 0:
                return

            freq = self.calc_data.calc_freq_piston_amort(speed, hod)
            if not freq or freq <= 0:
                return

            half_cycle_s = 1.0 / (2.0 * float(freq))
            # Gate must be < real half-cycle; keep reasonable floor/ceiling.
            gate_s = max(0.03, min(0.2, 0.45 * half_cycle_s))
            # Convert time (seconds) to fraction of sample_rate
            sr = float(self.collector.sample_rate)
            if sr > 0:
                gate_fraction = gate_s / sr
                self.collector.min_halfcycle_fraction = gate_fraction

            # сбор начнётся только после набора заданной скорости
            self.collector.set_speed_target(speed, tolerance=config.speed_tolerance / 100.0,
                                            max_wait=config.speed_wait_cycles)

        except Exception as e:
            self.logger.error(e)

    def _init_variables(self):
        self.logger = my_logger.get_logger(__name__)
        self.signals = ModelSignals()
        self.client = Client()
        self.writer: Writer | None = None
        self.reader = Reader()
        self.fc = FreqControl()
        self.parser = ParserSPG023MK()
        self.calc_data = CalcData()
        self.collector = CycleCollector()
        self.data_test = DataTest()
        self.state_dict = {'cycle_force': False,
                           'red_light': False,
                           'green_light': False,
                           'lost_control': True,
                           'excess_force': False,
                           'select_temper': False,
                           'safety_fence': False,
                           'traverse_block': False,
                           'state_freq': False,
                           'state_force': False,
                           'yellow_btn': False,
                           }
        self.switch_dict = {'traverse_block_left': False,
                            'traverse_block_right': False,
                            'alarm_highest_position': True,
                            'alarm_lowest_position': True,
                            'highest_position': False,
                            'lowest_position': False,
                            }
        self.buffer_state = ['null', 'null']

        self.counter = 0
        self.move_now = 0
        self.move_traverse = 0
        self.force_clear = 0
        self.force_correct = 0
        self.force_koef_offset = 0
        self.koef_force_list = []
        self.force_offset = 0
        self.min_point = 0
        self.max_point = 0
        self.stroke = 0

        self.timer_clear_statusbar = None
        self.timer_add_koef = None
        self.timer_calc_koef = None
        self.yellow_btn = YellowButton()
        # Страховка буфера: идёт ли чтение буфера, когда началось и когда пришли последние данные
        # Фильтр аварий от помех: сколько чтений подряд держится сигнал каждой аварии
        # ('traverse' - концевики траверсы, 'fence' - ограждение, 'temper' - перегрев)
        self.alarm_reads = {}
        # когда сигнал аварии появился и сколько он держится (до последнего чтения с сигналом), с
        self.alarm_since = {}
        self.alarm_held = {}
        # регистр входов 0x2005 по последнему чтению и с какого момента он такой -
        # для записи изменений в лог: (значение, время ПК, счётчик 0x2004, чтений)
        self._inputs_last = None
        # последние температуры - максимум испытания считается по медиане трёх,
        # чтобы одиночный выброс датчика не попадал в аварию и в архив
        self._recent_temps = deque(maxlen=3)
        self.buffer_reading = False
        self.buffer_reading_since = 0.0
        # номер текущей сессии чтения буфера (None - буфер не читается): результаты чтения
        # с другим номером - из прошлой сессии, ещё стоявшие в очереди сигналов Qt
        self.buffer_session_counter = 0
        # когда подана команда «стоп» в конце испытания (ожидание остановки шатуна)
        self.stop_cmd_at = 0.0
        self.buffer_session: int | None = None
        # бит 0 (буфер включён) по последнему чтению регистров - для записи буфера в файл
        self._dump_bit0 = None
        self.last_buffer_data = 0.0
        self.state_list = [0, 0, 0, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
        # Последние записанные значения бит, которыми управляет ПК (буфер, лампы).
        # state_list отстаёт от записей, поэтому без этого запись соседнего бита
        # затирала только что отправленный (лампа гасла сразу после включения)
        self.commanded_bits: dict[int, int] = {}
        # Общий итог конвейерного испытания по всем скоростям (для лампы стенда)
        self.conv_result_ok = True

        self.list_lab_result = []
        self.list_conv_result = []
        self.count_cascade = 0
        self.max_cascade = 0
        self.last_max_temper = -100

    def _init_flags(self):
        self.lbl_push_force = ''

        self.flag_test = False
        self.flag_test_launch = False
        self.flag_repeat = False
        self.flag_search_hod = False
        self.flag_cascade_done = False
        # В архив записаны данные испытания, но ещё нет end_test
        self.flag_archive_test_open = False
        # Температурное испытание идёт, накопленные точки ещё не сохранены в архив
        self.flag_temper_unsaved = False

        self.alarm_tag = ''
        self.flag_alarm = False
        self.flag_non_buffer = False

        self.flag_collect_done = False
        self.flag_collect_error = False
        self.flag_nmt_reached = False
        self.flag_mid_reached = False
        
    def _init_signals(self):
        self.reader.signals.result.connect(self._reader_result)
        self.writer.signals.check_buffer.connect(self.check_buffer_state)
        
    def log_exceptions(func):
        def wrapper(*args, **kwargs):
            try:
                return func(*args, **kwargs)
            except Exception as e:
                args[0].logger.error(
                    f'ERROR in {func.__name__}: {e}'
                )
        return wrapper

    @log_exceptions
    def _start_param_model(self):
        self._init_timer_clear_statusbar()
        self.client.connect_client()

        self.save_arch = WriterArch()
        self.save_arch.signals.status_msg.connect(self.signals.stbar_msg)
        self.save_arch.start()

        if self.client.flag_connect:
            self.writer = Writer(self.client.client)
            self.writer.timer_writer_start()

            self.reader.init_reader(self.client.client)
            self._init_signals()
            self.reader_start()

        else:
            self.status_bar_msg(f'Нет подключения к контроллеру')
            self.logger.warning(f'Нет подключения к контроллеру')

    def status_bar_msg(self, txt_bar):
        self.signals.stbar_msg.emit(txt_bar)
        self.timer_clear_statusbar.start()
        
    def clear_status_bar(self):
        self.signals.stbar_msg.emit(' ')
        self.timer_clear_statusbar.stop()
        
    def set_type_test(self, type_test: TypeTest):
        self.data_test.type_test = type_test
        
    def get_type_test(self) -> TypeTest:
        return self.data_test.type_test
        
    def set_amort(self, amort):
        self.data_test.amort = amort
        
    def set_speed_test(self, speed: float):
        self.data_test.speed_test = speed
        
    def get_speed_test(self) -> float:
        return self.data_test.speed_test
    
    def get_state_cycle_force(self) -> bool:
        return self.state_dict.get('cycle_force', False)

    def check_buffer_state(self, res, state):
        self.buffer_state = [res, state]
        
    def get_buffer_state(self):
        res = self.buffer_state[0]
        state = self.buffer_state[1]
        return res, state
    
    def reset_buffer_state(self):
        self.buffer_state = ['null', 'null']
        
    def reset_cascade_speed(self):
        self.flag_cascade_done = False
        self.count_cascade = 0
        self.max_cascade = len(self.data_test.speed_list)

    def set_next_step_count_cascade(self):
        self.count_cascade += 1
        
    def get_flag_cascade_done(self):
        return self.flag_cascade_done
    
    def reset_last_max_temper(self):
        self.last_max_temper = -100

    def reader_start(self):
        self.reader.reader_start()
        self.status_bar_msg(f'Чтение контроллера запущено')

    def reader_start_test(self):
        self.buffer_session_counter += 1
        self.buffer_session = self.buffer_session_counter
        dump.event('reader_start', '0x4000', f'session={self.buffer_session}')
        self.buffer_reading = True
        self.buffer_reading_since = time.monotonic()
        # данные новой сессии не продолжают старые: между сессиями шатун мог уйти далеко
        self.collector.on_stream_restart()
        self.reader.reader_start_test(self.buffer_session)
        self.status_bar_msg(f'Чтение буфера контроллера запущено')

    def reader_stop(self):
        self.reader.reader_stop()
        self.status_bar_msg(f'Чтение контроллера остановлено')

    def reader_stop_test(self):
        dump.event('reader_stop')
        self.buffer_session = None
        self.buffer_reading = False
        self.reader.reader_stop_test()
        self.status_bar_msg(f'Чтение буфера контроллера остановлено')

    def reader_exit(self):
        self.reader.reader_exit()
        
    @log_exceptions
    def _update_switch_dict(self, data):
        if data is not None:
            self.switch_dict.update(data)

    def _filter_alarm(self, name: str, active: bool, label: str):
        """
        Счёт чтений подряд, в которых держится сигнал аварии. Авария засчитывается от
        ALARM_FILTER_READS чтений (alarm_confirmed). Modbus-чтение защищено контрольной
        суммой, так что короткий сигнал - это реальный импульс на входе (дребезг концевика
        от вибрации, наводка): 12.10 одно чтение концевика траверсы при разгоне до 0.9 м/с
        дало ложную аварию при траверсе на месте
        """
        n = self.alarm_reads.get(name, 0)
        now = time.monotonic()
        if active:
            if n == 0:
                self.alarm_since[name] = now
            self.alarm_reads[name] = n + 1
            # длительность считается по последнему чтению с сигналом: в режиме буфера
            # концевики траверсы не читаются, и время без новых чтений не должно её копить
            self.alarm_held[name] = now - self.alarm_since.get(name, now)
        else:
            if 0 < n and not self.alarm_confirmed(name):
                self.logger.warning(f'{label}: сигнал аварии {n} чтение(я), '
                                    f'{self.alarm_held.get(name, 0) * 1000:.0f} мс и пропал - помеха, '
                                    f'авария не засчитана')
                dump.event('alarm_noise', label, n, f'{self.alarm_held.get(name, 0) * 1000:.0f}')
            elif n:
                self.logger.info(f'{label}: сигнал пропал, держался {self.alarm_held.get(name, 0):.1f} с')
            self.alarm_reads[name] = 0
            self.alarm_held[name] = 0.0

    def alarm_confirmed(self, name: str) -> bool:
        """
        Сигнал держится не меньше ALARM_FILTER_READS чтений и ALARM_FILTER_MS миллисекунд.
        Концевики траверсы - TRAVERSE_ALARM_MS. Одной длительности для верхнего мало (ложный
        сигнал бывает и дольше секунды), его ещё проверяют по положению - AlarmSteps
        """
        ms = config.traverse_alarm_ms if name.startswith('traverse') else config.alarm_filter_ms
        return (self.alarm_reads.get(name, 0) >= config.alarm_filter_reads
                and self.alarm_held.get(name, 0.0) * 1000 >= ms)

    def _log_inputs_change(self, res):
        """Изменение регистра входов 0x2005 - в лог целиком: какие биты сменились, сколько
        держалось прежнее значение по часам ПК и по счётчику контроллера 0x2004"""
        value, counter, now = res[5], res[4], time.monotonic()
        last = self._inputs_last
        if last is not None and last[0] == value:
            self._inputs_last = (*last[:3], last[3] + 1)
            return
        self._inputs_last = (value, now, counter, 1)
        if last is None:
            self.logger.info(f'Входы 0x2005 = {value:#06x}, 0x2003 = {res[3]:#06x}')
            return
        old, since, counter_old, reads = last
        bits = ' '.join(f'{b}:{old >> b & 1}->{value >> b & 1}' for b in range(16) if (old ^ value) >> b & 1)
        self.logger.info(f'Входы 0x2005: {old:#06x} -> {value:#06x} (биты {bits}), прежнее держалось '
                         f'{(now - since) * 1000:.0f} мс ПК / {(counter - counter_old) % 65536} мс контроллера, '
                         f'{reads} чтений; 0x2003 = {res[3]:#06x}, траверса {self.move_traverse}')

    def _count_traverse_alarm_reads(self):
        """Концевики траверсы - только при чтении регистров (в режиме буфера их нет).
        Верхний и нижний считаются отдельно: залипший один не должен подтверждать другой"""
        for name, key, label in (('traverse_up', 'alarm_highest_position', 'верхний'),
                                 ('traverse_down', 'alarm_lowest_position', 'нижний')):
            self._filter_alarm(name, not self.switch_dict.get(key, True),
                               f'Концевик траверсы ({label} аварийный, траверса {self.move_traverse})')

    def _count_state_alarm_reads(self):
        """Ограждение - из слова состояния (и регистры, и записи буфера)"""
        self._filter_alarm('fence', bool(self.state_dict.get('safety_fence', False)), 'Ограждение')

    def _update_temperature(self, temperature):
        """Текущая температура: максимум испытания по медиане трёх последних чтений + счёт перегрева"""
        self.data_test.temperature = temperature
        self._recent_temps.append(float(temperature))
        filtered = sorted(self._recent_temps)[len(self._recent_temps) // 2]
        self.data_test.max_temperature = max(self.data_test.max_temperature, filtered)

        amort = self.data_test.amort
        over = (amort is not None and self.get_type_test() != TypeTest.TEMPER
                and float(temperature) >= float(amort.max_temper))
        self._filter_alarm('temper', over, 'Температура')

    @log_exceptions
    def _update_state_dict(self, data):
        if data is not None:
            self.state_dict.update(data)
            
    def _init_timer_clear_statusbar(self):
        self.timer_clear_statusbar = QTimer()
        self.timer_clear_statusbar.setInterval(2000)
        self.timer_clear_statusbar.timeout.connect(self.clear_status_bar)

    def init_timer_koef_force(self):
        self.write_bit_force_cycle(1)
        self.timer_add_koef = QTimer()
        self.timer_add_koef.setInterval(50)
        self.timer_add_koef.timeout.connect(self._add_koef_force_in_list)
        self.timer_add_koef.start()

        self.timer_calc_koef = QTimer()
        self.timer_calc_koef.setInterval(1000)
        self.timer_calc_koef.timeout.connect(self._calc_and_save_force_koef)
        self.timer_calc_koef.start()

    def _add_koef_force_in_list(self):
        if self.force_clear != -100000.0:
            self.koef_force_list.append(self.force_correct)
        else:
            pass

    @log_exceptions
    def _calc_and_save_force_koef(self):
        self.timer_add_koef.stop()
        self.timer_calc_koef.stop()
        self.write_bit_force_cycle(0)

        if self.koef_force_list:
            self.force_koef_offset = round(statistics.fmean(self.koef_force_list), 1)
            self.koef_force_list.clear()
            self.signals.save_koef_force.emit('done')

        else:
            self.signals.save_koef_force.emit('bad')

    def cancel_koef_force(self):
        self.force_koef_offset = 0
            
    def check_max_temper_test(self):
        first = self.data_test.first_temperature
        second = self.data_test.second_temperature
        if self.get_type_test() == TypeTest.TEMPER:
            finish_temp = self.data_test.finish_temperature
        else:
            finish_temp = self.data_test.amort.max_temper
        if first < finish_temp and second < finish_temp:
            return True
        else:
            return False
        
    def is_collect_done(self):
        return self.flag_collect_done

    def stop_cycle_collection(self):
        self.collector.reset_active_collate()
        
    def is_motor_stopped(self):
        return self.collector.motor_stopped()
    
    def reset_nmt(self):
        """Сбросить сохранённую НМТ в коллекторе."""
        self.collector.clear_nmt()

    def is_nmt_reached(self):
        return self.flag_nmt_reached
    
    def is_mid_reached(self):
        return self.flag_mid_reached

    def _check_yellow_btn(self, source):
        if self.yellow_btn.update(self.state_dict.get('yellow_btn', False), source):
            self.logger.info(f'Нажата жёлтая кнопка ({source})')
            self.signals.yellow_pressed.emit()

    @log_exceptions
    def _reader_result(self, response, tag):
        if tag == 'reg':
            self._pars_regs_result(response.get('regs'))
        else:
            self._pars_buffer_result(response)

    @log_exceptions
    def _pars_regs_result(self, res):
        if not res:
            return
        else:
            result = self.parser.pars_response_from_regs(res)
            
            if result.get('force', None) is not None:
                self.force_clear = result.get('force', 0)
                self.force_correct = round(self.force_clear * config.force_koef, 1)
                self.force_offset = round(self.force_correct - self.force_koef_offset, 1)

            self.move_now = result.get('move')
            self.move_traverse = result.get('traverse')
            self.counter = result.get('counter')
            self.data_test.force_alarm = result.get('force_a')

            self.data_test.first_temperature = round(result.get('first_t'), 1)
            self.data_test.second_temperature = round(result.get('second_t'), 1)
            
            self._update_temperature(max(self.data_test.first_temperature,
                                         self.data_test.second_temperature))

            self._log_inputs_change(res)
            self._update_switch_dict(result.get('switch'))
            self._count_traverse_alarm_reads()
            self._update_state_dict(result.get('state'))
            self._count_state_alarm_reads()
            self.state_list = result.get('state_list')
            self._dump_state_bit0(result)
            self._check_yellow_btn('reg')

            if self.get_type_test() == TypeTest.SETTINGS:
                self.signals.win_set_update.emit('reg')

    @log_exceptions
    def _pars_buffer_result(self, res):
        if res.get('session') != self.buffer_session:
            # Результат прошлой сессии: был в очереди сигналов, пока главный поток завершал
            # этап и загружал программу следующего. Раньше он попадал в новую программу
            # коллектора как начало потока - скачок положения к свежим данным сбрасывал НМТ,
            # и доводка останавливала шатун не в НМТ (16.10: 4 из 4 таких случаев)
            count = res.get('count') or []
            dump.event('drop_old_result', f'session={res.get("session")}', f'current={self.buffer_session}',
                       f'records={len(count)}', f'no={count[0] if count else ""}..{count[-1] if count else ""}')
            return
        data = self.parser.pars_response_from_buffer(res)
        if not data:
            if not self.flag_non_buffer:
                self.flag_non_buffer = True
                self.logger.debug('Response from force sensor is None')
        else:
            self.flag_non_buffer = False
            self.last_buffer_data = time.monotonic()
            self.state_list = data.get('state_list')
            self._update_state_dict(data.get('state'))
            self._count_state_alarm_reads()
            # Буфер перед данными заполнен нулями: в такой записи бит 13 = 0, и при старой
            # инвертированной кнопке (0 = нажата) это давало ложное нажатие. В настоящей
            # записи буфера бит 0 (циклический опрос включён) всегда 1 - по нему и отсеиваем
            if (data.get('state') or {}).get('cycle_force'):
                self._check_yellow_btn('buffer')
            self._update_temperature(data.get('temper'))
            if self.get_type_test() == TypeTest.SETTINGS:
                self._send_data_in_set_win(data)
            else:
                event_state = self.collector.add_stream_dict(data)
                if event_state == PhaseState.DONE and not self.flag_collect_done:
                    self._handle_program_done()
                elif event_state == PhaseState.ERROR and not self.flag_collect_error:
                    self.flag_collect_error = True
                    self.logger.error('Error in collector/add_stream_dict')

    def _dump_state_bit0(self, result):
        """Запись в файл буфера: бит 0 слова состояния по чтению регистров сменился -
        буфер в контроллере реально включился/выключился (counter - счётчик 0x2004, мс)"""
        bit0 = self.state_list[0] if self.state_list else None
        if bit0 != self._dump_bit0:
            if self._dump_bit0 is not None:
                dump.event('state_bit0', f'{self._dump_bit0}->{bit0}', f'counter={result.get("counter")}',
                           f'move={result.get("move")}')
            self._dump_bit0 = bit0

    def _handle_program_done(self):
        step = self.collector.get_last_completed_step()
        result = self.collector.get_last_step_result()
        if step is None:
            return
        mode, _ = step
        dump.event('collector_done', mode.name, f'move_now={self.move_now}',
                   result if mode in (Mode.NMT_FINAL, Mode.MID_FINAL, Mode.STROKE_ONLY) else '')
        if mode == Mode.STROKE_ONLY:
            self.min_point, self.max_point, self.stroke = result[0]
        elif mode == Mode.COLLECT:
            self._check_test_speed()
            # avg = self.calc_data.average_cycles(result)
            # self._pars_result_avarage_cycles(avg)
            not_avg = self.calc_data.not_avarage_cycles(result[-1])
            self._pars_result_avarage_cycles(not_avg)
        elif mode == Mode.NMT_FINAL:
            self.flag_nmt_reached = True
        elif mode == Mode.MID_FINAL:
            self.flag_mid_reached = True
        self.flag_collect_done = True
        
    def _check_test_speed(self):
        """
        Фактическая скорость собранного оборота против заданной. Пишется в лог всегда
        (данные для подбора управляющей частоты ПЧ); если скорость так и не набралась - WARNING.
        Оператору не показывается (решение 21.10: оператору эта информация ни к чему)
        """
        v_set = self.get_speed_test()
        v_act = self.collector.last_cycle_speed
        if not v_set or v_act is None:
            return
        dev = (v_act / v_set - 1.0) * 100.0
        self.logger.info(f'Скорость испытания: задана {v_set} м/с, фактически {v_act:.3f} м/с ({dev:+.1f} %)')
        # предупреждаем, только если и собранный оборот вне допуска (ожидание могло
        # закончиться, а привод дотянуть скорость уже во время сбора)
        if self.collector.speed_not_reached and dev < -config.speed_tolerance:
            self.logger.warning(f'Скорость {v_set} м/с не набрана: испытание на фактической {v_act:.3f} м/с')

    def start_collect(self, with_data: bool, *, count_det: int=2, count_col: int=1):
        self.flag_collect_done = False
        self.flag_collect_error = False
        self.flag_nmt_reached = False
        if with_data:
            self.collector.load_program([
            (Mode.DETECT_ONLY, count_det),
            (Mode.COLLECT, count_col),
            ], skip_accel=True)
        else:
            self.collector.load_program([(Mode.DETECT_ONLY, count_det)], skip_accel=True)
        
    def start_collect_inf_cycle(self):
        self.flag_collect_done = False
        self.flag_collect_error = False
        self.flag_nmt_reached = False
        self.collector.load_program([(Mode.COLLECT, None)], skip_accel=False)
        self.collector.set_cycle_callback(self._pars_result_inf_cycles)
        
    def start_collect_wait_stop(self):
        self.flag_collect_done = False
        self.flag_collect_error = False
        self.flag_nmt_reached = False
        self.collector.load_program([(Mode.WAIT_STOP, None)], skip_accel=True)
        
    def start_find_stroke(self, count_str: int=2):
        self.min_point = 0
        self.max_point = 0
        self.stroke = 0
        self.flag_collect_done = False
        self.flag_collect_error = False
        self.flag_nmt_reached = False
        self.reset_nmt()
        self.collector.load_program([(Mode.STROKE_ONLY, count_str)], skip_accel=True)
        
    def start_nmt_position(self, *, tolerance_mm: float = 1.0, confirm_points: int = 2):
        self.flag_collect_done = False
        self.flag_collect_error = False
        self.flag_nmt_reached = False
        self.collector.set_nmt_params(tolerance=tolerance_mm, confirm_points=confirm_points)
        self.collector.load_program([(Mode.NMT_FINAL, None)], skip_accel=True, preserve_nmt=True)

    def start_mid_position(self, *, tolerance_mm: float = 2.0, confirm_points: int = 2):
        self.flag_collect_done = False
        self.flag_collect_error = False
        self.flag_mid_reached = False
        self.collector.set_mid_params(tolerance=tolerance_mm, confirm_points=confirm_points,
                                      lead=config.mid_lead)
        self.collector.load_program([(Mode.MID_FINAL, None)], skip_accel=True, preserve_nmt=True)
        
    def log_mid_stop_result(self):
        """DEBUG: где шатун фактически остановился после настройки хода (для подбора MID_LEAD)"""
        nmt, vmt = self.collector._mid_nmt_ref, self.collector._mid_vmt_ref
        if nmt is None or vmt is None or self.move_now is None:
            return
        mid = 0.5 * (nmt + vmt)
        self.logger.debug(f'Настройка хода: шатун остановился на {self.move_now:.1f}, середина {mid:.1f}, '
                          f'отклонение {self.move_now - mid:+.1f} мм (MID_LEAD {config.mid_lead})')

    def restart_buffer(self):
        """
        Страховка: перезапуск записи буфера в контроллере (выкл -> вкл). Чтение буфера
        возобновляется в WAIT_BUFFER после подтверждения buffer_on, программа сбора
        в collector сохраняется
        """
        self.reader_stop_test()
        self.write_bit_force_cycle(0)
        self.write_bit_force_cycle(1)

    def stop_collect(self):
        self.reader_stop_test()
        self.write_bit_force_cycle(0)

    @log_exceptions
    def _send_data_in_set_win(self, data):
        self.force_clear = data.get('force')[-1]
        self.force_correct = round(self.force_clear * config.force_koef, 1)
        self.force_offset = round(self.force_correct - self.force_koef_offset, 1)

        self.move_now = data.get('move')[-1]
        self.counter = data.get('count')[-1]
        self.data_test.first_temperature = self.data_test.temperature

        self.signals.win_set_update.emit('buf')
            
    def _pars_result_inf_cycles(self, result):
        if self.get_type_test() == TypeTest.TEMPER:
            self._pars_result_temper_test(result)

    def _pars_result_avarage_cycles(self, avg):
        # Дальше (график, расчёты, архив) перемещение идёт от НМТ = 0.
        # Сырой поток с линейки в collector не меняется - по нему ищутся НМТ/ВМТ
        avg = (self.calc_data.move_from_nmt(avg[0]), avg[1])
        if self.get_type_test() == TypeTest.CONV:
            self._pars_result_conv_test(avg)
        
        elif self.get_type_test() == TypeTest.TEMPER:
            pass
            
        else:
            self._pars_result_lab_test(avg)

    @log_exceptions
    def _calc_result_cycle(self, move, force):
        # force - уже с перевёрнутым знаком (отбой +, сжатие -) для всех испытаний,
        # отбой/сжатие берутся по модулю - в температурном оба положительные
        rec_clear, comp_clear = self.calc_data.middle_min_and_max_force(force)
        if self.data_test.flag_push_force:
            push_force = self.calc_data.calc_dynamic_push_force_array(move, force,
                                                                    self.data_test.static_push_force)
            self.data_test.dynamic_push_force = push_force
        else:
            push_force = self.data_test.static_push_force
            self.data_test.dynamic_push_force = 0

        # float(): усилие из collector - float32, и round() numpy-числа в numpy 2
        # при выводе даёт 112.41000366210938 вместо 112.41
        self.data_test.max_recoil = abs(round(float(rec_clear + push_force), 2))
        self.data_test.max_comp = abs(round(float(comp_clear + push_force), 2))

        self.data_test.power_amort = self.calc_data.calc_power_amort_array(move, force)

        self.data_test.freq_piston = self.calc_data.calc_freq_piston_amort(self.get_speed_test(),
                                                                          self.data_test.amort.hod)
    
    def _push_force_used(self):
        """Выталкивающая сила последнего расчёта: динамическая или статическая (по флагу)"""
        if self.data_test.flag_push_force:
            return self.data_test.dynamic_push_force
        return self.data_test.static_push_force

    @log_exceptions
    def _pars_result_lab_test(self, avg):
        self.data_test.move = avg[0]
        self.data_test.force = self.calc_data.correct_force_with_koef(avg[1],
                                                                      config.force_koef,
                                                                      self.force_koef_offset)
        self._calc_result_cycle(self.data_test.move, self.data_test.force)

        # на графике усилие как в цифрах: коэффициент + ноль датчика + выталкивающая сила
        # (в архив - без выталкивающей, она там отдельным полем)
        force_shown = CalcGraphValue.force_with_push(self.data_test.force, self._push_force_used())
        self.list_lab_result.append({'speed': self.get_speed_test(),
                                     'move': self.data_test.move[:],
                                     'force': force_shown})
        self.signals.update_lab_graph.emit((self.data_test.move, force_shown))
    
    @log_exceptions
    def _pars_result_conv_test(self, avg):
        self.data_test.move = avg[0]
        self.data_test.force = self.calc_data.correct_force_with_koef(avg[1],
                                                                      config.force_koef,
                                                                      self.force_koef_offset)
        self._calc_result_cycle(self.data_test.move, self.data_test.force)

        # на графике усилие как в цифрах: коэффициент + ноль датчика + выталкивающая сила
        # (в архив - без выталкивающей, она там отдельным полем)
        force_shown = CalcGraphValue.force_with_push(self.data_test.force, self._push_force_used())
        self.list_conv_result.append({'speed': self.get_speed_test(),
                                     'move': self.data_test.move[:],
                                     'force': force_shown})
        self.signals.update_conv_graph.emit((self.data_test.move, force_shown))

    @log_exceptions
    def _pars_result_temper_test(self, result):
        move = result[0]
        # Знак усилия переворачиваем так же, как в лабораторном (not_avarage_cycles):
        # раньше здесь его не переворачивали, а меняли местами отбой и сжатие - ноль датчика
        # и выталкивающая сила тогда учитывались с обратным знаком (отбой R - p вместо R + p)
        force = self.calc_data.correct_force_with_koef(-result[1],
                                                       config.force_koef,
                                                       self.force_koef_offset)
        self._calc_result_cycle(move, force)
        
        t = round(float(self.data_test.max_temperature), 1)

        if self.data_test.temper_list and abs(t - self.data_test.temper_list[-1]) < 1e-9:
            # температура та же — обновляем последнюю точку
            self.data_test.recoil_list[-1] = self.data_test.max_recoil
            self.data_test.comp_list[-1] = self.data_test.max_comp
            self.data_test.temper_list[-1] = t
        else:
            # новая температура — добавляем точку
            self.data_test.recoil_list.append(self.data_test.max_recoil)
            self.data_test.comp_list.append(self.data_test.max_comp)
            self.data_test.temper_list.append(t)
            
        self.signals.update_temper_graph.emit((self.data_test.recoil_list,
                                               self.data_test.comp_list,
                                               self.data_test.temper_list))
        
    @log_exceptions
    def _write_reg_state(self, bit, value, command=None):
        if bit in self.COMMANDED_BITS:
            self.commanded_bits[bit] = value

        com_list = self.state_list[:]
        for b, v in self.commanded_bits.items():
            com_list[b] = v
        com_list[bit] = value

        res = 0

        for i in range(16):
            res = res + com_list[i] * 2 ** i

        self.writer.write_out('reg',
                                values=[res],
                                reg_write=REG_STATE_WORD,
                                command=command)

    @log_exceptions
    def write_bit_force_cycle(self, value):
        if value == 1:
            # запись буфера в файл (BUFFER_DUMP): новый файл с первой команды buffer_on операции
            # (тип испытания до выбора на странице спецификации - None)
            type_test = self.get_type_test()
            dump.open('search_hod' if self.flag_search_hod
                      else type_test.name.lower() if type_test else 'other')
        self.reset_buffer_state()
        if value == 1:
            command = 'buffer_on'
        else:
            command = 'buffer_off'

        self._write_reg_state(0, value, command)

    @log_exceptions
    def write_bit_red_light(self, value):
        bit = self.state_dict.get('red_light', 0)
        if int(bit) != value or self.commanded_bits.get(1, value) != value:
            self._write_reg_state(1, value, command='red_light')

    @log_exceptions
    def write_bit_green_light(self, value):
        bit = self.state_dict.get('green_light', 0)
        if int(bit) != value or self.commanded_bits.get(2, value) != value:
            self._write_reg_state(2, value, command='green_light')

    @log_exceptions
    def write_bit_unblock_control(self):
        self._write_reg_state(3, 1, command='unblock_control')

    @log_exceptions
    def write_bit_emergency_force(self):
        self._write_reg_state(4, 1, command='reset_emergency_force')

    @log_exceptions
    def write_bit_select_temper(self, value):
        bit = self.state_dict.get('select_temper', 0)
        if int(bit) != value:
            self._write_reg_state(6, value, command='select_temper')

    @log_exceptions
    def write_emergency_force(self, value):
        arr = self.calc_data.emergency_force(value)
        self.writer.write_out('reg', values=arr, reg_write=REG_EMERGENCY_FORCE)
    
    @log_exceptions
    def fc_control(self, tag: str, adr: int, speed: float = None, freq: int = None, hod: int = None):
        if self.state_dict.get('lost_control'):
            self.write_bit_unblock_control()

        if self.state_dict.get('excess_force'):
            self.write_bit_emergency_force()
            
        if hod is None:
            if self.data_test.amort is None:
                hod = 120
            else:
                hod = self.data_test.amort.hod
            
        values, comm = self.fc.freq_command(tag, adr, speed, freq, hod)
        self.writer.write_out('FC', freq_command=values, command=comm)

    @log_exceptions
    def lamp_all_switch_on(self):
        """Включение всех индикаторов"""
        self.write_bit_green_light(1)
        QTimer.singleShot(200, lambda: self.write_bit_red_light(1))

    @log_exceptions
    def lamp_all_switch_off(self):
        """Выключение всех индикаторов"""
        self.write_bit_green_light(0)
        QTimer.singleShot(200, lambda: self.write_bit_red_light(0))

    @log_exceptions
    def lamp_green_switch_on(self):
        """Включение зелёного индикатора"""
        self.write_bit_green_light(1)

    @log_exceptions
    def lamp_red_switch_on(self):
        """Включение красного индикатора"""
        self.write_bit_red_light(1)
            
    @log_exceptions
    def result_conveyor_test(self, step):
        """
        Включение индикаторов, зелёный - в допусках, красный - нет.
        Индикатор в окне показывает результат своей скорости, лампа стенда - общий итог:
        если первая скорость не в допусках, лампа остаётся красной и после второй
        """
        amort = self.data_test.amort
        min_comp, max_comp = 0, 2000
        min_recoil, max_recoil = 0, 2000
        if step == 'one':
            min_comp, max_comp = amort.min_comp, amort.max_comp
            min_recoil, max_recoil = amort.min_recoil, amort.max_recoil
        elif step == 'two':
            min_comp, max_comp = amort.min_comp_2, amort.max_comp_2
            min_recoil, max_recoil = amort.min_recoil_2, amort.max_recoil_2
            
        flag_comp = min_comp < self.data_test.max_comp < max_comp
        flag_recoil = min_recoil < self.data_test.max_recoil < max_recoil
        step_ok = flag_comp and flag_recoil

        if step == 'one':
            self.conv_result_ok = step_ok
        else:
            self.conv_result_ok = self.conv_result_ok and step_ok

        self.signals.conv_result_lamp.emit(step, ColorLampConv.GREEN if step_ok else ColorLampConv.RED)

        if self.conv_result_ok:
            self.write_bit_red_light(0)
            self.lamp_green_switch_on()
        else:
            self.write_bit_green_light(0)
            self.lamp_red_switch_on()
            
    def work_interrupted_operator(self):
        self.signals.set_stage.emit(Stage.WAIT)
        self.lamp_all_switch_off()
        if self.client.flag_connect:
            self.fc_control(**{'tag': 'stop', 'adr': 1})
            self.fc_control(**{'tag': 'stop', 'adr': 2})
            self.stop_collect()
        self.flag_test_launch = False
        self.flag_test = False
        self.close_test_in_archive()
    
    @log_exceptions
    def flag_reset_start_test(self):
        if self.state_dict.get('excess_force', False) is True:
            self.write_bit_emergency_force()
        if self.state_dict.get('lost_control', False) is True:
            self.write_bit_unblock_control()
        self.lamp_all_switch_off()
        self.data_test.max_temperature = 0
        self._recent_temps.clear()
        self.alarm_tag = ''
        self.flag_alarm = False
            
    def flag_reset_stop_test(self):
        self.flag_test_launch = False
        self.flag_test = False

    def write_emergency_force_start_test(self):
        self.write_emergency_force(self.calc_data.excess_force(self.data_test.amort))

    def transition_via_buffer(
        self,
        next_stage: Stage,
        *,
        speed=None,
        adr=1,
        force_cycle=True,
        extra_fc=None
    ):
        """
        Унифицированный переход через WAIT_BUFFER.
        Parameters
        ----------
        next_stage : Stage
            Куда перейти после buffer_on
        speed : int | None
            Если задан — отправим fc_control speed
        adr : int
            Адрес привода
        force_cycle : bool
            Нужно ли включать force_cycle
        extra_fc : dict | None
            Любая дополнительная команда fc_control
        """
        if speed is not None:
            self.fc_control(tag='speed', adr=adr, speed=speed)
        if extra_fc:
            self.fc_control(**extra_fc)
        if force_cycle:
            self.write_bit_force_cycle(1)

        self.signals.set_next_stage.emit(next_stage)
        self.signals.set_stage.emit(Stage.WAIT_BUFFER)
        
    def test_move_cycle(self):
        self.reset_nmt()
        self.start_collect(with_data=False, count_det=2)
        hod = self.data_test.amort.hod if self.data_test.amort else 120
        speed = self.calc_data.definition_speed_by_hod('slow', hod)
        self.transition_via_buffer(Stage.TEST_MOVE_CYCLE, speed=speed,
                                   extra_fc={'tag': 'up', 'adr': 1})
        
    def pumping(self):
        self.start_collect(with_data=False, count_det=2)
        hod = self.data_test.amort.hod if self.data_test.amort else 120
        speed = self.calc_data.definition_speed_by_hod('fast', hod)
        self.transition_via_buffer(Stage.PUMPING, speed=speed,
                                   extra_fc={'tag': 'up', 'adr': 1})
    
    def test_on_two_speed(self, ind: int):
        if ind == 1:
            self.start_collect(with_data=True, count_col=2)
            speed = self.data_test.amort.speed_one
            self.set_speed_test(speed)
            self._tune_cycle_collector_for_speed()
            self.transition_via_buffer(Stage.TEST_SPEED_ONE, speed=speed,
                                       extra_fc={'tag': 'up', 'adr': 1})

        elif ind == 2:
            self.start_collect(with_data=True, count_col=2)
            speed = self.data_test.amort.speed_two
            self.set_speed_test(speed)
            self._tune_cycle_collector_for_speed()
            self.transition_via_buffer(Stage.TEST_SPEED_TWO, speed=speed,
                                       extra_fc={'tag': 'up', 'adr': 1})
    
    def test_lab_hand_speed(self):
        self.start_collect(with_data=True, count_col=2)
        speed = self.get_speed_test()
        self._tune_cycle_collector_for_speed()
        self.transition_via_buffer(Stage.TEST_LAB_HAND_SPEED, speed=speed,
                                   extra_fc={'tag': 'up', 'adr': 1})
    
    def test_lab_cascade(self):
        if self.count_cascade < self.max_cascade:
            self.flag_cascade_done = False
            self.start_collect(with_data=True, count_col=2)
            speed = self.data_test.speed_list[self.count_cascade]
            self.set_speed_test(speed)  
            self._tune_cycle_collector_for_speed()
            self.transition_via_buffer(Stage.TEST_LAB_CASCADE, speed=speed,
                                       extra_fc={'tag': 'up', 'adr': 1})
        
        else:
            self.flag_cascade_done = True

    def test_temper(self):
        # точки копятся с нуля на каждый запуск (в т.ч. при повторе испытания)
        self.data_test.reset_temper_test()
        self.flag_temper_unsaved = True
        self.start_collect_inf_cycle()
        speed = self.get_speed_test()
        self._tune_cycle_collector_for_speed()
        self.transition_via_buffer(Stage.TEST_TEMPER, speed=speed,
                                   extra_fc={'tag': 'up', 'adr': 1})
    
    def check_finish_temper_test(self):
        if self.data_test.max_temperature != self.last_max_temper:
            self.last_max_temper = self.data_test.max_temperature
            if self.data_test.max_temperature <= self.data_test.finish_temperature:
                return False
            else:
                return True

    def stop_gear_end_test(self):
        self.stop_cmd_at = time.monotonic()
        self.start_collect_wait_stop()
        self.transition_via_buffer(Stage.STOP_GEAR_END_TEST, extra_fc={'tag': 'stop', 'adr': 1})

    def stop_gear_min_pos(self):
        self.start_nmt_position()
        hod = self.data_test.amort.hod if self.data_test.amort else 120
        speed = self.calc_data.definition_speed_by_hod('slow', hod)
        self.transition_via_buffer(Stage.STOP_GEAR_MIN_POS, speed=speed,
                                   extra_fc={'tag': 'up', 'adr': 1})
        
    def search_hod(self):
        self.alarm_tag = ''
        self.flag_alarm = False
        self.flag_search_hod = True
        
        self.start_find_stroke()
        hod = self.data_test.amort.hod if self.data_test.amort else 120
        speed = self.calc_data.definition_speed_by_hod('fast', hod)
        self.transition_via_buffer(Stage.SEARCH_HOD, speed=speed,
                                   extra_fc={'tag': 'up', 'adr': 1})
        
    def move_gear_set_pos(self):
        dump.open('set_gear')
        self.start_mid_position()
        hod = self.data_test.amort.hod if self.data_test.amort else 120
        speed = self.calc_data.definition_speed_by_hod('slow', hod)
        self.transition_via_buffer(Stage.POS_SET_GEAR, speed=speed,
                                   extra_fc={'tag': 'up', 'adr': 1})

    def write_data_in_archive(self, tag, data=None):
        self.save_arch.write_arch_out(tag, data)
        if tag == 'data':
            self.flag_archive_test_open = True

    def begin_test_in_archive(self):
        """
        Начало нового испытания: если предыдущее осталось в файле без end_test
        (вылет программы, остановка без закрытия записи), writer допишет end_test,
        чтобы при чтении архива испытания не склеились
        """
        self.flag_archive_test_open = False
        self.write_data_in_archive('begin_test')
        
    @log_exceptions
    def save_data_test_in_archive(self):
        type_test = self.get_type_test()
        data_dict = {'move_graph': list(self.data_test.move),
                     'force_graph': list(self.data_test.force),
                     'type_test': type_test.name.lower(),
                     'speed': self.get_speed_test(),
                     'operator_name': self.data_test.operator.name,
                     'operator_rank': self.data_test.operator.rank,
                     'serial': self.data_test.serial,
                     'amort': self.data_test.amort,
                     'flag_push_force': int(self.data_test.flag_push_force),
                     'static_push_force': self.data_test.static_push_force,
                     'dynamic_push_force': self.data_test.dynamic_push_force,
                     'max_temperature': self.data_test.max_temperature,
                    }
        self.write_data_in_archive('data', data_dict)
    
    @log_exceptions
    def save_temper_test_in_archive(self):
        self.flag_temper_unsaved = False
        data_dict = {'temper_graph': self.data_test.temper_list[:],
                     'temper_recoil_graph': self.data_test.recoil_list[:],
                     'temper_comp_graph': self.data_test.comp_list[:],
                     'type_test': 'temper',
                     'speed': self.get_speed_test(),
                     'operator_name': self.data_test.operator.name,
                     'operator_rank': self.data_test.operator.rank,
                     'serial': self.data_test.serial,
                     'amort': self.data_test.amort,
                     'flag_push_force': int(self.data_test.flag_push_force),
                     'static_push_force': self.data_test.static_push_force,
                     'dynamic_push_force': self.data_test.dynamic_push_force,
                     'max_temperature': self.data_test.max_temperature,
                    }
        self.write_data_in_archive('data', data_dict)

    def close_test_in_archive(self):
        """
        Прерывание испытания (кнопки, аварии): температурное сохраняется с уже
        накопленными точками, незакрытая запись (каскад) закрывается end_test
        """
        if self.flag_temper_unsaved:
            self.flag_temper_unsaved = False
            points = len(self.data_test.temper_list)
            if points:
                self.save_temper_test_in_archive()
                self.logger.info(f'Прерванное температурное испытание сохранено в архив, точек: {points}')
        self.write_end_test_in_archive()

    def write_end_test_in_archive(self):
        """Закрывает запись испытания в архиве. Повторный вызов без новых данных ничего не пишет"""
        if self.flag_archive_test_open:
            self.flag_archive_test_open = False
            self.write_data_in_archive('end_test')
