import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

import test_plugin as fixture
from bilibili_api import Credential


DIARY = fixture.SUBSCRIPTIONS.DiaryMonitor.check.__globals__
UID = 672328094
START = 1796800000
TARGET = fixture.Event.unified_msg_origin


def card(identifier, published=START + 1, likes=1, comments=1):
    return {'dynamic_card_item': {
        'id_str': str(identifier), 'topic_id': 36443,
        'basic': {'comment_type': 11, 'comment_id_str': str(identifier + 1000)},
        'modules': {
            'module_author': {'mid': 100, 'name': f'作者{identifier}', 'pub_ts': published},
            'module_dynamic': {'desc': {'text': '今天的手帐'}},
            'module_stat': {'like': {'count': likes}, 'comment': {'count': comments}},
        },
    }}


def page(*cards, more=False):
    return {'topic_card_list': {'items': list(cards), 'has_more': more, 'offset': 'next'}}


def reply(rpid, mid=UID, root=0):
    return {'rpid_str': str(rpid), 'member': {'mid': str(mid), 'uname': '嘉然今天吃什么'},
            'ctime': START + 5, 'root': root, 'content': {'message': f'留言{rpid}'}}


class DiaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixture.PluginTests.asyncSetUp(self)
        self.monitor = self.plugin.subscriptions
        self.monitor.poll = self.pause
        self.config.update(notify_diary_likes=True, notify_diary_comments=True)
        await self.plugin.initialize()
        self.assertEqual(self.monitor.sources, [('diary', 36443, '嘉心糖的手帐本 · 嘉然互动')])
        self.credential = Credential(sessdata='test-session')
        self.clock = START
        self.cards = AsyncMock(return_value=page(card(500, START - 1, likes=0, comments=0)))
        self.reactions = AsyncMock(return_value={'items': [{'mid': str(UID), 'action': '赞了'}]})
        self.replies = AsyncMock(return_value={'replies': []})
        self.enterContext(patch.dict(DIARY, time=lambda: self.clock))
        self.enterContext(patch.object(fixture.SUBSCRIPTIONS, 'time', lambda: self.clock))
        self.enterContext(patch.object(DIARY['topic'].Topic, 'get_cards', self.cards))
        self.enterContext(patch.object(DIARY['dynamic'].Dynamic, 'get_reaction', self.reactions))
        self.enterContext(patch.object(DIARY['comment'], 'get_comments_lazy', self.replies))
        self.enterContext(patch.object(asyncio, 'sleep', AsyncMock()))
        await self.check()
        self.reactions.assert_not_awaited()
        self.replies.assert_not_awaited()
        self.clock += 30

    async def pause(self):
        await asyncio.Future()

    async def check(self):
        return await self.monitor.check(None, self.credential, TARGET, 'diary', 36443)

    def reload(self):
        self.monitor.state = json.loads(self.monitor.state_path.read_text(encoding='utf-8'))

    async def test_pagination_exact_identity_and_restart(self):
        other = card(6)
        other['dynamic_card_item']['topic_id'] = 42
        self.cards.side_effect = [page(card(1), card(2, START, likes=0, comments=0), other, more=True), page(card(3, likes=0, comments=0))]
        self.reactions.side_effect = [
            {'items': [{'mid': UID, 'action': '转发了'}, {'mid': 8, 'action': '赞了'}],
             'has_more': True, 'offset': 'second'},
            {'items': [{'mid': str(UID), 'action': '赞了'}]},
        ]
        child = reply(11, root=10)
        self.replies.return_value = {'replies': [{**reply(10, mid=99), 'replies': [child]}],
                                     'top_replies': [child, reply(12)], 'top': {'upper': reply(12)}}
        await self.check()
        self.assertEqual(self.cards.call_args.kwargs['sort_by'].value, 3)
        self.assertEqual(self.cards.call_args.kwargs['offset'], 'next')
        self.assertEqual(self.reactions.call_args.kwargs['offset'], 'second')
        self.assertEqual(self.replies.call_args.args[0], 1001)
        self.assertEqual(self.replies.call_args.args[1].value, 11)
        self.assertEqual(len(self.context.sent), 1)
        text = self.context.sent[0][1]
        self.assertIn('点赞 1 条，评论 2 条', text)
        self.assertEqual(text.count('https://t.bilibili.com/1'), 1)
        self.assertIn('留言11', text)
        self.reload()
        self.cards.side_effect = None
        self.cards.return_value = page(card(1, comments=4))
        self.clock += 900
        await self.check()
        self.assertEqual(len(self.context.sent), 1)
        self.assertEqual(self.reactions.await_count, 2)
        self.assertIn('留言12', self.monitor.diary_details(TARGET, 1))
        self.assertNotIn('留言10', self.monitor.diary_details(TARGET, 1))

    async def test_burst_cooldown_persistent_queue_details_and_failure(self):
        self.cards.return_value = page(*(card(i, comments=0) for i in range(1, 13)))
        await self.check()
        self.assertEqual(len(self.context.sent), 1)
        text = self.context.sent[0][1]
        self.assertIn('点赞 12 条', text)
        self.assertEqual(text.count('https://'), 12)
        self.assertEqual(len(self.context.forwards[0]), 13)
        self.assertNotIn('另有', text)
        self.clock += 120
        self.cards.return_value = page(card(13, comments=0))
        self.assertIn('待合并推送 1 条', await self.check())
        self.reload()
        self.clock += 479
        self.cards.return_value = page(card(14, comments=0))
        await self.check()
        self.assertEqual(len(self.context.sent), 1)
        self.clock += 1
        self.cards.return_value = page()
        self.context.fail = True
        with self.assertRaises(RuntimeError):
            await self.check()
        self.reload()
        self.context.fail = False
        await self.check()
        self.assertEqual(len(self.context.sent), 2)
        self.assertIn('点赞 2 条', self.context.sent[-1][1])
        self.clock += 610
        await self.check()
        self.assertEqual(len(self.context.sent), 2)
        messages = [msg async for msg in self.owner.diary(fixture.Event(), 1)]
        self.assertIn('第 1/5 页', messages[0])
        self.assertIn('作者14', messages[0])
        self.assertIn('页码范围', self.monitor.diary_details(TARGET, 6))
        event = fixture.Event()
        event.unified_msg_origin = 'other'
        self.assertEqual([msg async for msg in self.owner.diary(event)], ['请在 Jupiter 绑定的会话中查看手帐互动。'])

    async def test_later_comment_without_login_does_not_claim_likes(self):
        self.credential = Credential()
        self.cards.return_value = page(card(7, comments=0))
        self.assertIn('SESSDATA', await self.check())
        self.replies.assert_not_awaited()
        self.clock += 300
        self.cards.return_value = page(card(7))
        self.replies.return_value = {'replies': [reply(4), reply(8, 123)]}
        self.config['message_templates'] = {'diary_comment': '{话题} {正文} {链接}'}
        await self.check()
        self.assertEqual(self.context.sent, [(TARGET, '嘉心糖的手帐本 留言4 https://t.bilibili.com/7')])
        self.reactions.assert_not_awaited()
        self.clock += 86400
        await self.check()
        self.assertEqual(self.replies.await_count, 2)
        self.assertEqual(len(self.context.sent), 1)
        self.assertNotIn('留言4', self.monitor.diary_details(TARGET, 1))

    async def test_reposts_and_empty_lists_retry_changed_counts(self):
        self.cards.return_value = page(card(1))
        self.reactions.return_value = {'items': [{'mid': UID, 'action': '转发了'}, {'mid': 1, 'action': '赞了'}]}
        self.assertIn('评论列表部分为空', await self.check())
        self.assertFalse(self.context.sent)
        self.cards.return_value = page(card(1, likes=2))
        self.reactions.return_value = {'items': []}
        self.assertIn('点赞', await self.check())
        self.reactions.return_value = {'items': [{'mid': UID, 'action': '赞了'}]}
        self.replies.return_value = {'replies': [reply(10, 99)]}
        await self.check()
        self.assertIn('嘉然点赞了 作者1', self.context.sent[0][1])
        self.assertNotIn('评论', self.context.sent[0][1])

    async def test_disabled_defaults_and_config_validation(self):
        self.config.update(notify_diary_likes=False, notify_diary_comments=False)
        self.assertEqual(fixture.SUBSCRIPTIONS.sources_from_config(self.config), [])
        with self.assertRaises(ValueError):
            fixture.WEBUI.validated_config(self.config, {'diary_interval_seconds': 119})
        self.assertTrue(fixture.WEBUI.validated_config(self.config, {'notify_diary_likes': True})['notify_diary_likes'])
        await self.plugin.terminate()
        replacement = fixture.PLUGIN.Jupiter(self.context, self.config)
        self.addAsyncCleanup(replacement.terminate)
        await replacement.initialize()
        self.assertIsNone(replacement.runtime.subscriptions.task)
        self.reload()
        self.assertFalse(any(self.monitor.state.values()))

    async def test_independent_poll_stops_and_cancels(self):
        monitor = fixture.SUBSCRIPTIONS.SubscriptionMonitor(self.config, AsyncMock(), AsyncMock())
        started = asyncio.Event()

        async def wait(*args):
            started.set()
            await asyncio.Future()

        monitor.check = wait
        await monitor.initialize()
        await asyncio.wait_for(started.wait(), 1)
        await asyncio.gather(*monitor.stop(), return_exceptions=True)
        self.assertTrue(monitor.diary_task.done())
        self.assertTrue(monitor.diary_check_task.cancelled())

    async def test_union_paginates_until_both_count_and_time_are_covered(self):
        cutoff = self.clock - 72 * 3600
        for recent, expected in ((0, 200), (175, 200), (200, 200), (237, 237)):
            with self.subTest(recent=recent):
                rows = [card(i, cutoff + recent - i, likes=0, comments=0) for i in range(1, 261)]
                # An old pinned card and a repeated card cannot fill the quota.
                rows = [card(999, cutoff - 10000), rows[0], *rows]
                pages = [{'topic_card_list': {'items': rows[i:i + 20], 'offset': str(i + 20),
                                               'has_more': i + 20 < len(rows)}}
                         for i in range(0, len(rows), 20)]
                self.cards.side_effect = pages
                posts = await DIARY['latest_posts'](self.credential, cutoff)
                self.assertEqual(list(posts), [str(i) for i in range(1, expected + 1)])

    async def test_old_posts_silent_baseline_and_later_automatic_interactions(self):
        published = START - 90000
        self.cards.return_value = page(card(31, published), card(32, published, likes=0, comments=0))
        self.replies.return_value = {'replies': [{**reply(1), 'ctime': START - 600}]}
        await self.check()
        self.assertFalse(self.context.sent)
        self.reload()
        self.cards.return_value = page(card(31, published, comments=2), card(32, published, comments=0))
        self.replies.return_value['replies'].append(reply(2))
        await self.check()
        self.assertEqual(len(self.context.sent), 1)
        text = self.context.sent[0][1]
        self.assertIn('点赞 1 条，评论 1 条', text)
        self.assertIn('留言2', text)
        self.assertNotIn('留言1', text)
        self.assertIn('作者32 · 点赞', text)

    async def test_manual_reads_all_posts_and_never_changes_delivery_state(self):
        self.config.update(bili_sessdata='test', notify_diary_likes=False, notify_diary_comments=False)
        key = fixture.SUBSCRIPTIONS.source_key(TARGET, 'diary', 36443)
        before = json.loads(self.monitor.state_path.read_text())[key]
        self.cards.return_value = page(*(card(i, START - 1000) for i in range(1, 26)))
        self.replies.return_value = {'replies': [{**reply(50), 'ctime': START - 5}]}
        event = fixture.Event()
        ack = [msg async for msg in self.owner.diary_test(event)]
        self.assertIn('已开始', ack[0])
        task = self.monitor.diary_test_task
        duplicate = [msg async for msg in self.owner.diary_test(event)]
        self.assertIn('已有', duplicate[0])
        self.assertIs(self.monitor.diary_test_task, task)
        await task
        self.assertEqual(self.reactions.await_count, 25)
        self.assertEqual(self.replies.await_count, 25)
        self.assertEqual(json.loads(self.monitor.state_path.read_text())[key], before)
        self.assertEqual(len(self.context.sent), 1)
        target, text = self.context.sent[0]
        self.assertEqual(target, TARGET)
        self.assertIn('嘉然点赞 25 条', text)
        self.assertIn('嘉然评论 25 条', text)
        self.assertIn('留言50', text)
        self.assertEqual(text.count('https://'), 25)
        self.assertNotIn('/jupiter_diary', text)

    async def test_manual_coverage_above_200_and_auto_not_suppressed(self):
        self.config['bili_sessdata'] = 'test'
        rows = [card(i, likes=0, comments=0) for i in range(1000, 1200)]
        rows.append(card(123, comments=0))
        pages = [{'topic_card_list': {'items': rows[i:i + 20], 'offset': str(i + 20), 'has_more': i < 200}}
                 for i in range(0, 201, 20)]
        self.cards.side_effect = pages * 2
        await self.monitor.run_diary_test(TARGET)
        self.assertIn('范围 201 条', self.context.sent[0][1])
        self.assertIn('作者123', self.context.sent[0][1])
        await self.check()
        self.assertEqual(len(self.context.sent), 2)
        self.assertIn('作者123', self.context.sent[1][1])

    async def test_manual_unreadable_lists_limited_and_missing_session(self):
        self.cards.return_value = page(card(10))
        await self.monitor.run_diary_test(TARGET)
        text = self.context.sent[-1][1]
        self.assertIn('点赞未检测', text)
        self.assertIn('评论未能核实', text)
        self.assertNotIn('点赞 0 条', text)
        self.reactions.assert_not_awaited()
        self.config['bili_sessdata'] = 'not-a-real-cookie'
        limited = RuntimeError('private data')
        limited.code = -412
        self.reactions.side_effect = limited
        await self.monitor.run_diary_test(TARGET)
        self.assertIn('限流', self.context.sent[-1][1])
        self.assertNotIn('private data', self.context.sent[-1][1])
        self.cards.side_effect = [page(card(10), more=True), page(card(11), more=True)]
        await self.monitor.run_diary_test(TARGET)
        self.assertIn('未能完整读取', self.context.sent[-1][1])

    async def test_manual_guard_and_cancel_on_unload(self):
        event = fixture.Event()
        event.unified_msg_origin = 'other'
        self.assertIn('绑定', [msg async for msg in self.owner.diary_test(event)][0])
        self.assertIsNone(self.monitor.diary_test_task)
        started = asyncio.Event()

        async def wait_for_shutdown(**kwargs):
            started.set()
            await asyncio.Future()

        self.cards.side_effect = wait_for_shutdown
        self.monitor.start_diary_test(TARGET)
        await asyncio.wait_for(started.wait(), 1)
        await self.plugin.terminate()
        self.assertTrue(self.monitor.diary_test_task.cancelled())
        self.assertFalse(self.context.sent)

    async def last(self):
        messages = [msg async for msg in self.owner.diary_last(fixture.Event())]
        self.assertEqual(len(messages), 1)
        return messages[0]

    async def test_last_no_network_empty_and_session_isolation(self):
        before = self.cards.await_count
        self.assertIn('暂无记录', await self.last())
        self.assertEqual(self.cards.await_count, before)
        self.cards.return_value = page(card(1, comments=0))
        await self.check()
        self.assertIn('距上次点赞', await self.last())
        event = fixture.Event()
        event.unified_msg_origin = 'other'
        self.assertIn('绑定', [msg async for msg in self.owner.diary_last(event)][0])
        self.assertIn('暂无记录', self.monitor.diary_last('other'))

    async def test_72h_includes_old_137th_and_more_than_200(self):
        # All 210 posts are >24h but <72h old. Include interactions at ranks
        # 137 and 210 to distinguish the time rule from the minimum count.
        rows = [card(i, START - 2 * 86400 - i, likes=int(i in (137, 210)), comments=0)
                for i in range(1, 211)]
        pages = [{'topic_card_list': {'items': rows[i:i + 20], 'offset': str(i + 20),
                                      'has_more': i + 20 < len(rows)}} for i in range(0, len(rows), 20)]
        self.cards.side_effect = pages * 2
        self.config['bili_sessdata'] = 'test'
        await self.check()
        self.assertFalse(self.context.sent)
        await self.monitor.run_diary_test(TARGET)
        self.assertIn('近 72 小时 210 条', self.context.sent[0][1])
        self.assertIn('作者137', self.context.sent[0][1])
        self.assertIn('作者210', self.context.sent[0][1])

    async def test_initial_and_repeated_manual_records_do_not_reset_or_notify(self):
        self.config['bili_sessdata'] = 'test'
        self.cards.return_value = page(card(44, START - 86400))
        self.replies.return_value = {'replies': [{**reply(10), 'ctime': START - 20},
                                                 {**reply(20), 'ctime': START - 80}]}
        await self.monitor.run_diary_test(TARGET)
        self.assertIn('距上次评论或回复：50秒', await self.last())
        self.assertIn('距上次点赞（估算）：0秒 ～ 1天0小时0分', await self.last())
        self.clock += 120
        await self.monitor.run_diary_test(TARGET)
        await self.check()
        self.assertEqual(len(self.context.sent), 2)  # only the two manual summaries
        self.assertIn('距上次点赞（估算）：2分0秒 ～', await self.last())
        self.assertIn('距上次评论或回复：2分50秒', await self.last())
        self.clock += 5 * 86400
        self.cards.return_value = page()
        await self.check()
        self.reload()
        self.assertIn('距上次点赞（估算）：5天', await self.last())
        self.assertIn('距上次评论或回复：5天', await self.last())

    async def test_latest_comment_by_time_failed_delivery_and_like_bounds(self):
        self.cards.return_value = page(card(500, START - 1))
        self.replies.return_value = {'replies': [{**reply(40), 'ctime': START + 10},
                                                 {**reply(41), 'ctime': START + 2}]}
        self.context.fail = True
        with self.assertRaises(RuntimeError):
            await self.check()
        self.reload()
        self.clock += 10
        report = await self.last()
        self.assertIn('距上次点赞（估算）：10秒 ～ 40秒', report)
        self.assertIn('距上次评论或回复：30秒', report)
        self.assertIn('距最近一次已记录互动：10秒 ～ 30秒', report)
        self.context.fail = False
        self.clock += 120
        self.cards.return_value = page(card(500, START - 1, comments=2))
        self.replies.return_value = {'replies': [dict(reply(42), ctime=self.clock - 6, root=7)]}
        await self.check()
        self.assertIn('距最近一次已记录互动：6秒', await self.last())
        self.assertTrue(self.context.sent)
        self.assertIn('留言42', self.context.sent[0][1])

    async def test_migrate_existing_like_and_comment_before_history_expires(self):
        key = fixture.SUBSCRIPTIONS.source_key(TARGET, 'diary', 36443)
        self.monitor.save_state(key, {
            'since': {'like': START, 'comment': START},
            'posts': {'100': {'published': START, 'liked': True, 'like_checked': START + 5}},
            'pending': [{'kind': 'comment', 'at': START + 15, 'fields': {
                '评论时间': DIARY['event_time'](START + 4, START)}}], 'history': [],
        })
        await self.plugin.terminate()
        replacement = fixture.PLUGIN.Jupiter(self.context, self.config)
        self.addAsyncCleanup(replacement.terminate)
        replacement.runtime.subscriptions.poll = self.pause
        await replacement.initialize()
        report = replacement.runtime.subscriptions.diary_last(TARGET)
        self.assertIn('距上次点赞（估算）：25秒 ～ 30秒', report)
        self.assertIn('距上次评论或回复：26秒', report)

    async def test_full_merged_report_23_likes_5_comments_and_local_replay(self):
        self.config['bili_sessdata'] = 'test'
        self.cards.return_value = page(*(card(i, comments=int(i <= 5)) for i in range(1, 24)))
        body = '[示例表情]' * 110 + '末尾'
        self.replies.return_value = {'replies': [{**reply(10), 'content': {'message': body}}]}
        await self.monitor.run_diary_test(TARGET)
        self.assertEqual(len(self.context.sent), 1)
        nodes = self.context.forwards[0]
        self.assertEqual(len(nodes), 24)
        self.assertTrue(all(node.uin == '123456' and node.name == 'Jupiter' for node in nodes))
        text = self.context.sent[0][1]
        self.assertIn('嘉然点赞 23 条', text)
        self.assertIn('嘉然评论 5 条', text)
        self.assertEqual(text.count(body), 5)
        self.assertEqual(text.count('https://'), 23)
        self.reload()
        await self.monitor.run_diary_test(TARGET)
        self.assertIn('暂无新发布', self.context.sent[-1][1])
        self.assertEqual(self.reactions.await_count, 23)
        self.assertEqual(self.replies.await_count, 5)
        calls = self.cards.await_count
        self.assertEqual([msg async for msg in self.owner.diary_result(fixture.Event())], [])
        self.assertEqual(self.cards.await_count, calls)
        self.assertEqual(self.context.sent[-1][1], text)

    async def test_incremental_includes_same_second_and_skips_changed_old_counts(self):
        self.config['bili_sessdata'] = 'test'
        self.cards.return_value = page(card(5, START, likes=0, comments=0), card(4, START - 1, comments=0))
        await self.monitor.run_diary_test(TARGET)
        self.reload()
        self.cards.return_value = page(card(6, START, comments=0), card(5, START),
                                       card(4, START - 1), card(3, START - 2), more=True)
        calls = self.cards.await_count
        await self.monitor.run_diary_test(TARGET)
        self.assertEqual(self.cards.await_count, calls + 1)
        self.assertEqual(self.reactions.await_count, 2)
        self.replies.assert_not_awaited()
        self.assertIn('新增 1 条', self.context.sent[-1][1])
        self.assertIn('作者6', self.context.sent[-1][1])
        self.assertNotIn('作者5', self.context.sent[-1][1])
        await self.monitor.run_diary_test(TARGET)
        self.assertIn('暂无新发布', self.context.sent[-1][1])
        self.assertEqual(self.reactions.await_count, 2)
        self.assertIn('暂无', await self.monitor.replay_diary('another', 1, 'manual'))

    async def test_rate_limit_only_retries_unfinished_parts(self):
        self.config['bili_sessdata'] = 'test'
        self.cards.return_value = page(card(7), card(6, comments=0))
        limited = RuntimeError()
        limited.code = -412
        self.replies.side_effect = [limited, {'replies': [reply(55)]}]
        await self.monitor.run_diary_test(TARGET)
        self.assertIn('限流', self.context.sent[-1][1])
        self.assertEqual(self.reactions.await_count, 1)
        await self.monitor.run_diary_test(TARGET)
        self.assertEqual(self.reactions.await_count, 2)
        self.assertIn('留言55', self.context.sent[-1][1])
        self.assertIn('嘉然点赞 1 条', self.context.sent[-1][1])
        await self.monitor.run_diary_test(TARGET)
        self.assertIn('暂无新发布', self.context.sent[-1][1])

    async def test_long_comment_overflow_and_auto_replay(self):
        self.cards.return_value = page(*(card(i, comments=int(i == 99)) for i in range(1, 100)))
        self.replies.return_value = {'replies': [
            {**reply(10), 'content': {'message': '全文' * 1000 + '结束'}}, reply(11, root=10)]}
        await self.check()
        self.assertEqual(len(self.context.sent), 1)
        first = self.context.sent[0][1]
        self.assertIn('结束', first)
        self.assertIn('留言11', first)
        self.assertIn('/jupiter_diary_result 2 auto', first)
        await self.monitor.replay_diary(TARGET, 2, 'auto')
        self.assertEqual((first + self.context.sent[1][1]).count('https://'), 99)
        self.assertEqual(len(self.context.forwards), 2)

    async def test_rejected_forward_falls_back_to_one_page_and_preserves_report(self):
        self.config['bili_sessdata'] = 'test'
        self.cards.return_value = page(card(3, comments=0), card(4, comments=0))
        self.context.client.call_action.side_effect = RuntimeError('no login info')
        await self.monitor.run_diary_test(TARGET)
        self.assertEqual(len(self.context.sent), 1)
        self.assertIn('下一页 /jupiter_diary_result 2 manual_text', self.context.sent[0][1])
        self.assertFalse(self.context.forwards)
        self.context.client.call_action.side_effect = None
        await self.monitor.replay_diary(TARGET, 2, 'manual_text')
        self.assertIn('作者3', self.context.sent[-1][1])
        await self.monitor.replay_diary(TARGET, 1, 'manual')
        self.assertEqual(len(self.context.forwards[0]), 3)

    async def test_failed_delivery_replays_without_second_scan(self):
        self.config['bili_sessdata'] = 'test'
        self.context.fail = True
        self.cards.return_value = page(card(32, comments=0))
        await self.monitor.run_diary_test(TARGET)
        self.assertIn('/jupiter_diary_result', self.monitor.diary.progress)
        self.context.fail = False
        self.reload()
        await self.monitor.run_diary_test(TARGET)
        self.assertIn('暂无新发布', self.context.sent[0][1])
        await self.monitor.replay_diary(TARGET, 1, 'manual')
        self.assertIn('作者32', self.context.sent[-1][1])
        self.reactions.assert_awaited_once()
