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
        self.assertEqual(text.count('https://'), 5)
        self.assertIn('另有 7 条', text)
        self.assertLess(len(text), 900)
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
        cutoff = self.clock - 86400
        for recent, expected in ((0, 100), (73, 100), (100, 100), (137, 137)):
            with self.subTest(recent=recent):
                rows = [card(i, cutoff + recent - i, likes=0, comments=0) for i in range(1, 161)]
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
        before = self.monitor.state_path.read_bytes()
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
        self.assertEqual(self.monitor.state_path.read_bytes(), before)
        self.assertEqual(len(self.context.sent), 1)
        target, text = self.context.sent[0]
        self.assertEqual(target, TARGET)
        self.assertIn('嘉然点赞 25 条', text)
        self.assertIn('嘉然评论 25 条', text)
        self.assertIn('留言50', text)
        self.assertEqual(text.count('https://'), 5)
        self.assertNotIn('/jupiter_diary', text)

    async def test_manual_coverage_above_100_and_auto_not_suppressed(self):
        self.config['bili_sessdata'] = 'test'
        rows = [card(i, likes=0, comments=0) for i in range(1000, 1100)]
        rows.append(card(123, comments=0))
        pages = [{'topic_card_list': {'items': rows[i:i + 20], 'offset': str(i + 20), 'has_more': i < 100}}
                 for i in range(0, 101, 20)]
        self.cards.side_effect = pages * 2
        await self.monitor.run_diary_test(TARGET)
        self.assertIn('范围 101 条', self.context.sent[0][1])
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
