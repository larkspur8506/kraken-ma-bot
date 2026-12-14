from tests.test_admin_ui import BaseCase
from app.admin_ui import _overview_body, _record_cards, render_admin_card


class MobilePanel(BaseCase):
    def test_legs_and_account(self):
        self.db.conn.executemany(
            "INSERT INTO mr_trades(signal_date,state,net_pnl,created_at,updated_at) VALUES(?,?,?,1,1)",
            [('a','CLOSED',2), ('b','CLOSED',-1), ('c','OPEN',None), ('d','SKIPPED',None)])
        p = dict(why=[], flows_supported=False, network={'reachable':True},
                 account={'total_realized':10, 'fees_total':0.33},
                 perf=dict(n=1, wins=1, long=0, short=1, avg_r=2.18, total_r=2.18))
        html = _overview_body(self.deps, p)
        for text in ['+9.67 U', '+2.18 R', '+1.00 U', '50%', '100%']:
            self.assertIn(text, html)
        self.assertNotIn('+10.00 U', html.split('<h2>策略绩效</h2>')[1])
        self.db.conn.execute("UPDATE mr_trades SET net_pnl=NULL WHERE signal_date='a'")
        self.assertIn('1 笔净额待核实', _overview_body(self.deps,p))
        p['network'] = {'reachable': False}
        self.assertIn('仓位待核实', _overview_body(self.deps,p))

    def test_labels_and_confirmation(self):
        self.assertIn('data-label="内容"', _record_cards('<tr><th>内容</th></tr><tr><td>test</td></tr>'))
        html = render_admin_card(self.deps)
        self.assertEqual(html.count("name='on'"), 2)
        self.assertIn('<details><summary>暂停开仓</summary>', html)
        self.assertIn('确认暂停开仓', html)
        self.assertNotIn('确认解除暂停', html)
        self.assertIn('确认启用 MR 腿', html)
