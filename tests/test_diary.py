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
        self.cards = AsyncMock(return_value=page(card(5, START - 1)))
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

    async def test_new_only_pagination_exact_identity_and_restart(self):
        other = card(6)
        other['dynamic_card_item']['topic_id'] = 42
        self.cards.side_effect = [page(card(1), card(2, START), other, more=True), page(card(3, likes=0, comments=0))]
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
        self.replies.assert_awaited_once()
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
