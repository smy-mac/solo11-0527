import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from basculebook.audit import audit
from basculebook.demo import Fixture
from basculebook.ledger import connect, initialize, query, submit

A_LOADS = {'W': 3, 'M': 4, 'E': 5, 'X': 7}
B_LOADS = {'W': 2, 'M': 6, 'E': 3, 'X': 3}


def request(op, key, at=0, expected=None, **data):
    return dict(op=op, request_id=key, at=at, expected_versions=expected or {}, data=data,
                source_id='test-observer', receipt_id=key)


class RoadLoadTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.db = self.enterContext(closing(connect(Path(tmp) / 'load.sqlite')))
        initialize(self.db)
        self.f = Fixture(self.db)

    def ready(self, limit=None):
        self.f.opening('road', 0, road_open=True)
        self.f.send('road', 'configure', 'register', sections=['W', 'M', 'E', 'X'], gap_limit=5)
        if limit is not None:
            self.f.send('road', 'load_limit', limit=limit)

    def vehicle(self, key, section, action, code='OK', trip=1, loads=None, direction='forward'):
        data = dict(id=key, section=section, action=action, trip=trip, direction=direction)
        if loads is not None:
            data['loads'] = loads
        return self.f.send('road', 'vehicle', code=code, **data)

    def park_a(self):
        self.vehicle('甲', 'W', 'enter', loads=A_LOADS)
        self.vehicle('甲', 'W', 'clear')
        self.vehicle('甲', 'M', 'enter')
        self.vehicle('甲', 'M', 'clear')
        self.vehicle('甲', 'E', 'enter')

    def drive_off(self, key, sections):
        for section in sections:
            self.vehicle(key, section, 'enter')
            self.vehicle(key, section, 'clear')

    def view(self, name):
        return self.f.view(name)

    def test_limit8_denies_second_entry_and_front_still_exits(self):
        self.ready(8)
        self.park_a()
        # 乙进 W 后合计虽只有 7，甲下一步到 X 会到 9，过渡也不腾额度
        result = self.vehicle('乙', 'W', 'enter', code='LOAD_LIMIT_EXCEEDED', loads=B_LOADS)
        self.assertEqual(result['details']['vehicle'], '甲')
        self.assertEqual(result['details']['section'], 'X')
        self.assertEqual(result['details']['total']['numerator'], 9)
        self.assertEqual(result['details']['limit']['numerator'], 8)
        # 拒绝后查询仍只有甲在桥上
        self.assertEqual(list(query(self.db, 'vehicle_occupancies')['objects']),
                         ['vehicle_occupancies/甲'])
        control = self.view('road_control/bridge')
        self.assertEqual(control['load_queue'], ['甲'])
        self.assertEqual(control['load_total']['numerator'], 5)
        # 甲仍能驶入 X 并清离
        self.vehicle('甲', 'E', 'clear')
        self.vehicle('甲', 'X', 'enter')
        self.assertEqual(self.view('vehicle_occupancies/甲')['load_reserved']['numerator'], 7)
        self.vehicle('甲', 'X', 'clear')
        self.assertEqual(self.view('vehicle_occupancies/甲')['status'], 'clear')
        self.assertEqual(audit(self.db)['code'], 'OK')

    def test_limit9_admits_exact_total(self):
        self.ready(9)
        self.park_a()
        # 推演中甲进 X 的一步恰好等于限额，可以通行
        self.vehicle('乙', 'W', 'enter', loads=B_LOADS)
        control = self.view('road_control/bridge')
        self.assertEqual(control['load_queue'], ['甲', '乙'])
        self.assertEqual(control['load_total']['numerator'], 7)
        row = self.view('vehicle_occupancies/乙')
        self.assertEqual(row['load_reserved']['numerator'], 2)
        self.assertEqual([part['section'] for part in row['load_remaining']], ['M', 'E', 'X'])
        self.assertEqual(row['load_exit_blocked_by'], '甲')
        self.assertEqual(audit(self.db)['code'], 'OK')

    def test_limit12_convoy_retreat_and_unlock(self):
        self.ready(12)
        self.park_a()
        self.vehicle('乙', 'W', 'enter', loads=B_LOADS)
        # 后续回执不能替换当初绑定的清单，一致复述不算替换
        self.vehicle('乙', 'W', 'clear', code='LOAD_MANIFEST_CONFLICT',
                     loads={'W': 9, 'M': 6, 'E': 3, 'X': 3})
        self.vehicle('乙', 'W', 'clear', loads=B_LOADS)
        row = self.view('vehicle_occupancies/乙')
        self.assertEqual((row['status'], row['section']), ('transition', 'W'))
        self.assertEqual(row['load_reserved']['numerator'], 2)
        # 换进去一刻只有 11，但甲随后进 X 会到 13；按排定次序乙要等甲退清
        result = self.vehicle('乙', 'M', 'enter', code='LOAD_EXIT_ORDER')
        self.assertEqual(result['details']['ahead'], ['甲'])
        # 查询保留乙已清 W 的过渡实绩和 2 kN 占额
        row = self.view('vehicle_occupancies/乙')
        self.assertEqual((row['status'], row['section']), ('transition', 'W'))
        self.assertEqual(row['load_reserved']['numerator'], 2)
        self.assertEqual(row['load_exit_blocked_by'], '甲')
        # 封路、双侧落栏后，清桥判断仍看到甲和过渡中的乙
        self.f.seal()
        self.f.send('road', 'unlock', code='ROAD_OCCUPIED_OR_UNKNOWN')
        # 封路后按有效安排先把甲送到 X 并实清
        self.vehicle('甲', 'E', 'clear')
        self.vehicle('甲', 'X', 'enter')
        self.vehicle('甲', 'X', 'clear')
        # 乙再从过渡位置进 M，按序驶完并实清尾段
        self.vehicle('乙', 'M', 'enter')
        row = self.view('vehicle_occupancies/乙')
        self.assertEqual(row['load_reserved']['numerator'], 6)
        self.assertIsNone(row['load_exit_blocked_by'])
        self.vehicle('乙', 'M', 'clear')
        self.drive_off('乙', ('E', 'X'))
        control = self.view('road_control/bridge')
        self.assertEqual(control['load_total']['numerator'], 0)
        self.assertEqual(control['load_queue'], [])
        # 其余互锁条件齐备，重新拔销建立新的桥面代次
        self.f.send('road', 'unlock')
        self.assertEqual(self.view('road_control/bridge')['generation'], 1)
        self.assertEqual(audit(self.db)['code'], 'OK')

    def test_limit13_fixed_exit_order_defers_rear_vehicle(self):
        self.ready(13)
        self.park_a()
        self.vehicle('乙', 'W', 'enter', loads=B_LOADS)
        self.vehicle('乙', 'W', 'clear')
        # 限额 13 下两车本可交错走完，但签发时甲先走已排定，先送到的乙进 M 要等甲履行
        self.vehicle('乙', 'M', 'enter', code='LOAD_EXIT_ORDER')
        control = self.view('road_control/bridge')
        self.assertEqual(control['load_queue'], ['甲', '乙'])
        self.assertEqual(self.view('vehicle_occupancies/乙')['load_exit_blocked_by'], '甲')
        # 甲履行退桥后，值班员才能放乙走
        self.vehicle('甲', 'E', 'clear')
        self.vehicle('甲', 'X', 'enter')
        self.vehicle('甲', 'X', 'clear')
        self.vehicle('乙', 'M', 'enter')
        self.assertEqual(self.view('vehicle_occupancies/乙')['load_reserved']['numerator'], 6)
        self.vehicle('乙', 'M', 'clear')
        self.drive_off('乙', ('E', 'X'))
        self.assertEqual(audit(self.db)['code'], 'OK')

    def test_manifest_binding_and_convoy_direction(self):
        self.ready(12)
        self.park_a()
        # 首次进桥必须带该趟逐段荷载清单
        self.vehicle('乙', 'W', 'enter', code='LOAD_MANIFEST_REQUIRED')
        # 本次只办单向车队
        self.vehicle('乙', 'X', 'enter', code='LOAD_CONVOY_DIRECTION',
                     direction='reverse', loads=B_LOADS)
        self.vehicle('乙', 'W', 'enter', loads=B_LOADS)
        self.vehicle('乙', 'W', 'clear')
        # 换段回执与绑定清单不符被拒
        self.vehicle('乙', 'M', 'enter', code='LOAD_MANIFEST_CONFLICT',
                     loads={'W': 2, 'M': 5, 'E': 3, 'X': 3})
        self.vehicle('甲', 'E', 'clear')
        self.drive_off('甲', ('X',))
        self.drive_off('乙', ('M', 'E', 'X'))
        # 旧趟重送不能给新趟增减荷载
        resend = request('vehicle', '乙-trip1-resend', id='乙', trip=1, section='W',
                         action='enter', direction='forward', loads=B_LOADS)
        self.assertEqual(submit(self.db, 'road', 'execute', resend)['code'], 'FACT_CONFLICT')
        # 新趟需要绑定新清单
        self.vehicle('乙', 'W', 'enter', trip=2, code='LOAD_MANIFEST_REQUIRED')
        self.vehicle('乙', 'W', 'enter', trip=2, loads={'W': 1, 'M': 1, 'E': 1, 'X': 1})
        row = self.view('vehicle_occupancies/乙')
        self.assertEqual(row['trip'], 2)
        self.assertEqual(row['loads']['W']['numerator'], 1)
        self.assertEqual(audit(self.db)['code'], 'OK')

    def test_load_limit_requires_confirmed_empty_road(self):
        self.ready()
        self.vehicle('甲', 'W', 'enter')
        self.f.send('road', 'load_limit', code='ROAD_OCCUPIED_OR_UNKNOWN', limit=8)
        self.vehicle('甲', 'W', 'clear')
        # 段间过渡中的车辆仍占用桥面，不能启用
        self.f.send('road', 'load_limit', code='ROAD_OCCUPIED_OR_UNKNOWN', limit=8)
        self.drive_off('甲', ('M', 'E', 'X'))
        self.f.send('road', 'load_limit', limit=8)
        self.vehicle('乙', 'W', 'enter', code='LOAD_MANIFEST_REQUIRED')
        self.assertEqual(audit(self.db)['code'], 'OK')

    def test_book_without_limit_unchanged(self):
        self.ready()
        self.vehicle('甲', 'W', 'enter')
        self.vehicle('甲', 'W', 'clear')
        self.drive_off('甲', ('M',))
        self.vehicle('甲', 'E', 'enter')
        # 未启用限载的账照旧：不核荷载、不排退桥次序、不留清单
        self.vehicle('乙', 'W', 'enter', loads=B_LOADS)
        self.vehicle('乙', 'W', 'clear')
        self.vehicle('乙', 'M', 'enter')
        row = self.view('vehicle_occupancies/乙')
        self.assertNotIn('loads', row)
        self.assertNotIn('load_reserved', row)
        self.assertNotIn('load_queue', self.view('road_control/bridge'))
        self.assertEqual(self.view('vehicle_occupancies/甲')['status'], 'section')
        self.assertEqual(audit(self.db)['code'], 'OK')


if __name__ == '__main__':
    unittest.main()
