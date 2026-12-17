"""New posts in 嘉心糖的手帐本, scoped to the bound conversation."""
import asyncio
from copy import deepcopy
from dataclasses import dataclass
from time import time

from bilibili_api import comment, dynamic, topic

from .activity_time import event_time
from .comments import CommentMonitor, dynamic_title, mapping, number, reply_body, reply_id
from .templates import render


TOPIC_ID = 36443
TOPIC_NAME = '嘉心糖的手帐本'
DIANA_UID = 672328094
WINDOW = 24 * 3600
MAX_PAGES = 5
MAX_JOBS = 16
REFRESH = 3600
DIGEST_INTERVAL = 600


@dataclass(frozen=True)
class Post:
    id: str
    published: int
    item: dict

    def count(self, kind):
        stat = mapping(self.item['modules'].get('module_stat'))
        count = mapping(stat.get(kind)).get('count')
        return number(count) if count is not None else None

    def fields(self, now):
        author = self.item['modules']['module_author']
        return {
            '话题': TOPIC_NAME, '用户名': '嘉然今天吃什么', 'UID': str(DIANA_UID),
            '作者': str(author.get('name') or author.get('mid') or '用户')[:80],
            '作品标题': dynamic_title(self.item, self.id), '链接': f'https://t.bilibili.com/{self.id}',
            '检测时间': event_time(now, now),
        }


async def latest_posts(credential, cutoff):
    feed = topic.Topic(TOPIC_ID, credential=credential)
    offset = None
    posts = {}
    for _ in range(MAX_PAGES):
        data = await feed.get_cards(ps=20, offset=offset, sort_by=topic.TopicCardsSortBy.NEW)
        page = mapping(data.get('topic_card_list'))
        rows = page.get('items')
        if not isinstance(rows, list):
            raise ValueError('话题列表返回格式异常')
        times = []
        for row in map(mapping, rows):
            item = mapping(row.get('dynamic_card_item'))
            if not item or item.get('visible') is False or number(item.get('topic_id', TOPIC_ID)) != TOPIC_ID:
                continue
            identifier = number(item.get('id_str'))
            published = number(mapping(mapping(item.get('modules')).get('module_author')).get('pub_ts'))
            if not identifier or not published:
                continue
            times.append(published)
            if published > cutoff:
                posts[str(identifier)] = Post(str(identifier), published, item)
        if rows and not times and not posts:
            raise ValueError('话题未返回可识别的动态')
        # A pinned old card alone must not suppress the next page.
        if not page.get('has_more') or not times or max(times[-2:]) <= cutoff:
            break
        cursor = page.get('offset')
        if not cursor or cursor == offset:
            break
        offset = cursor
        await asyncio.sleep(1)
    return posts


class UnavailableList(Exception):
    """Stats show interactions but the API returned an empty list."""


async def liked(post, credential):
    entry = dynamic.Dynamic(int(post.id), credential=credential)
    offset = ''
    for _ in range(3):
        page = await entry.get_reaction(offset=offset)
        rows = page.get('items')
        if not isinstance(rows, list):
            raise ValueError('动态互动列表返回格式异常')
        if not offset and not rows and post.count('like'):
            raise UnavailableList
        for row in map(mapping, rows):
            if number(row.get('mid')) == DIANA_UID and row.get('action') in {'赞了', '点赞了'}:
                return True
        cursor = page.get('offset')
        if not page.get('has_more') or not cursor or cursor == offset:
            break
        offset = cursor
        await asyncio.sleep(1)
    return False


async def comments_by_diana(post, credential):
    basic = mapping(post.item.get('basic'))
    oid = number(basic.get('comment_id_str') or basic.get('rid_str'))
    kind = number(basic.get('comment_type'))
    if not oid or kind not in {1, 11, 12, 17}:
        return []
    data = await comment.get_comments_lazy(oid, comment.CommentResourceType(kind), credential=credential)
    if 'replies' not in data or not isinstance(data['replies'], (list, type(None))):
        raise ValueError('评论列表返回格式异常')
    parents = list(data['replies'] or []) + list(data.get('top_replies') or [])
    parents.extend([mapping(data.get('upper')).get('top'), mapping(data.get('top')).get('upper')])
    if not any(parents) and post.count('comment'):
        raise UnavailableList
    matches = {}
    for parent in map(mapping, parents):
        for row in (parent, *map(mapping, parent.get('replies') or [])):
            mid = number(row.get('mid') or row.get('mid_str') or mapping(row.get('member')).get('mid'))
            if mid == DIANA_UID and reply_id(row) and number(row.get('ctime')) >= post.published:
                matches[reply_id(row)] = row
    return sorted(matches.values(), key=reply_id)


def compact(value, limit):
    text = ' '.join(value.split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def digest(config, events):
    if len(events) == 1:
        event = events[0]
        text = render(config, 'diary_' + event['kind'], event['fields'])
        if len(text) <= 900 and text.count('\n') <= 12:
            return text
    grouped = {}
    likes = 0
    for event in events:
        fields = event['fields']
        row = grouped.setdefault(fields['链接'], {'author': fields['作者'], 'like': False, 'comments': []})
        if event['kind'] == 'like':
            row['like'] = True
            likes += 1
        else:
            row['comments'].append(fields['正文'])
    lines = [f'【{TOPIC_NAME}】嘉然点赞 {likes} 条，评论 {len(events) - likes} 条']
    # Give comments priority in a burst and keep one link per post.
    rows = sorted(grouped.items(), key=lambda pair: not pair[1]['comments'])
    for link, row in rows[:5]:
        actions = ['点赞'] if row['like'] else []
        comments = row['comments']
        if comments:
            actions.append(f'评论 {len(comments)} 条：{compact(comments[0], 60)}')
        lines.append(f"{compact(row['author'], 24)} · {'、'.join(actions)}\n{link}")
    if len(rows) > 5:
        lines.append(f'另有 {len(rows) - 5} 条手帐')
    lines.append('管理员可发 /jupiter_diary 查看互动明细')
    return '\n'.join(lines)


def details(state, page):
    events = [event for event in reversed(state.get('history', [])) if event['at'] > time() - WINDOW]
    if not events:
        return '最近 24 小时暂无已推送的手帐互动。'
    pages = (len(events) + 2) // 3
    if not 1 <= page <= pages:
        return f'请使用 /jupiter_diary 页码，页码范围为 1 至 {pages}。'
    lines = [f'【嘉然手帐互动】第 {page}/{pages} 页']
    for event in events[(page - 1) * 3:page * 3]:
        fields = event['fields']
        action = '点赞（检测时间）' if event['kind'] == 'like' else fields['动作'] + '：' + compact(fields['正文'], 160)
        stamp = fields.get('评论时间', fields['检测时间'])
        lines.append(f"{stamp} · {compact(fields['作者'], 24)}\n{action}\n{fields['链接']}")
    if page < pages:
        lines.append(f'下一页 /jupiter_diary {page + 1}')
    return '\n'.join(lines)


class DiaryMonitor:
    def __init__(self, config, send, save_state):
        self.config = config
        self.send = send
        self.save_state = save_state

    @staticmethod
    async def collect(post, kind, record, credential, pending):
        if kind == 'like':
            if await liked(post, credential):
                stamp = int(time())
                pending.append({'kind': kind, 'at': stamp, 'fields': post.fields(stamp)})
                record['liked'] = True
            return
        for reply in await comments_by_diana(post, credential):
            seen = record.setdefault('seen', [])
            if reply_id(reply) in seen:
                continue
            stamp = int(time())
            fields = {
                **post.fields(stamp), '评论者': '嘉然今天吃什么', '正文': reply_body(reply),
                '动作': '回复了评论' if number(reply.get('root')) else '发布了评论',
                '评论时间': event_time(reply['ctime'], stamp),
            }
            pending.append({'kind': kind, 'at': stamp, 'fields': fields})
            seen.append(reply_id(reply))

    async def flush(self, target, key, state):
        pending = state['pending']
        if not pending or ('last_sent' in state and time() - state['last_sent'] < DIGEST_INTERVAL):
            return
        await self.send(target, digest(self.config, pending))
        state['history'] = (state['history'] + pending)[-100:]
        state['pending'] = []
        state['last_sent'] = int(time())
        self.save_state(key, state)

    async def check(self, credential, target, key, previous):
        now = int(time())
        state = deepcopy(previous) if previous else {'since': {}, 'posts': {}, 'pending': [], 'history': []}
        since = {kind: state['since'].get(kind, now) for kind in ('like', 'comment')
                 if self.config.get(f'notify_diary_{kind}s')}
        if not since:
            return
        state['since'] = since
        for field in ('history', 'pending'):
            state[field] = [e for e in state[field] if e['at'] > now - WINDOW and e['kind'] in since]
        cutoff = max(now - WINDOW, min(since.values()))
        records = state['posts']
        for identifier in list(records):
            if records[identifier]['published'] <= cutoff:
                del records[identifier]
        # Establish the activation time even if Bilibili is unavailable on startup.
        if state != previous:
            self.save_state(key, deepcopy(state))

        missing_login = 'like' in since and not credential.has_sessdata()
        if missing_login and 'comment' not in since:
            await self.flush(target, key, state)
            return '点赞需要填写有效的 SESSDATA'
        try:
            posts = await latest_posts(credential, cutoff)
        except Exception:
            await self.flush(target, key, state)
            raise
        jobs = []
        for post in posts.values():
            record = records.setdefault(post.id, {'published': post.published})
            for kind, start in since.items():
                if post.published <= start or (kind == 'like' and (missing_login or record.get('liked'))):
                    continue
                count = post.count(kind)
                if count == 0:
                    record[kind] = 0
                    continue
                checked = record.get(kind + '_checked', 0)
                changed = kind not in record or record[kind] != count
                if changed or now - checked >= REFRESH:
                    jobs.append((not changed, record.get(kind + '_attempt', 0), -post.published, post.id, kind))

        # Bound request volume and rotate past failing posts.
        unavailable = set()
        errors = []
        try:
            for _, _, _, identifier, kind in sorted(jobs)[:MAX_JOBS]:
                post, record = posts[identifier], records[identifier]
                record[kind + '_attempt'] = now
                await asyncio.sleep(1)
                try:
                    await self.collect(post, kind, record, credential, state['pending'])
                except UnavailableList:
                    unavailable.add('点赞' if kind == 'like' else '评论')
                    continue
                except Exception as error:
                    if getattr(error, 'code', None) != 12002:
                        errors.append(error)
                        if CommentMonitor.rate_limited(error):
                            break
                        continue
                record[kind] = post.count(kind)
                record[kind + '_checked'] = now
        finally:
            # Persist detections together with queued messages. Retries don't
            # require the original post to remain visible or its counts to change.
            if state != previous:
                self.save_state(key, deepcopy(state))
        await self.flush(target, key, state)
        if errors:
            raise errors[0]
        status = [f'已检查 {len(posts)} 条新手帐']
        if state['pending']:
            status.append(f"待合并推送 {len(state['pending'])} 条互动")
        if len(jobs) > MAX_JOBS:
            status.append(f'待查 {len(jobs) - MAX_JOBS} 项')
        if missing_login:
            status.append('点赞需要填写有效的 SESSDATA')
        if unavailable:
            status.append('、'.join(sorted(unavailable)) + '列表部分为空，请检查登录状态或可见范围')
        return ' · '.join(status)
