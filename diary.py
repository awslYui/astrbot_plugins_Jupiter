"""Recent posts in 嘉心糖的手帐本, scoped to the bound conversation."""
import asyncio
from copy import deepcopy
from dataclasses import dataclass
from time import time

from bilibili_api import comment, dynamic, topic

from .activity_time import event_time
from .comments import CommentMonitor, dynamic_title, mapping, number, reply_body, reply_id
from .diary_activity import MIN_POSTS, WINDOW, observe_comment, observe_like
from .diary_report import grouped_report
from .templates import render


TOPIC_ID = 36443
TOPIC_NAME = '嘉心糖的手帐本'
DIANA_UID = 672328094
HISTORY_TTL = 24 * 3600
REQUEST_TIMEOUT = 45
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


async def latest_posts(credential, cutoff, after=0):
    feed = topic.Topic(TOPIC_ID, credential=credential)
    offset = None
    posts = {}
    offsets = set()
    while True:
        data = await asyncio.wait_for(
            feed.get_cards(ps=20, offset=offset, sort_by=topic.TopicCardsSortBy.NEW), REQUEST_TIMEOUT,
        )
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
            posts[str(identifier)] = Post(str(identifier), published, item)
        # Continue through sparse pages and duplicated cards. One pinned old
        # card at the start of a page must not end a busy day's scan.
        if not page.get('has_more'):
            break
        if times and (max(times[-2:]) < after or (len(posts) >= MIN_POSTS and max(times[-2:]) < cutoff)):
            break
        cursor = page.get('offset')
        if not cursor or cursor in offsets:
            raise ValueError('话题分页中断，未取得完整范围')
        offsets.add(cursor)
        offset = cursor
        await asyncio.sleep(1)
    ordered = sorted(posts.values(), key=lambda post: (post.published, int(post.id)), reverse=True)
    return {post.id: post for index, post in enumerate(ordered)
            if index < MIN_POSTS or post.published >= cutoff}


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
        if not page.get('has_more'):
            return False
        if not cursor or cursor == offset:
            break
        offset = cursor
        await asyncio.sleep(1)
    # A partial list cannot establish the lower bound for a later like.
    return None


async def comments_by_diana(post, credential):
    basic = mapping(post.item.get('basic'))
    oid = number(basic.get('comment_id_str') or basic.get('rid_str'))
    kind = number(basic.get('comment_type'))
    if not oid or kind not in {1, 11, 12, 17}:
        raise UnavailableList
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
    likes = sum(event['kind'] == 'like' for event in events)
    heading = f'【{TOPIC_NAME}】嘉然点赞 {likes} 条，评论 {len(events) - likes} 条'
    return grouped_report(heading, events, 'auto')


def details(state, page):
    events = [event for event in reversed(state.get('history', [])) if event['at'] > time() - HISTORY_TTL]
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
    def __init__(self, config, send, save_state, record_activity):
        self.config = config
        self.send = send
        self.save_state = save_state
        self.record_activity = record_activity
        self.detail_lock = asyncio.Lock()
        self.progress = ''

    async def collect(self, target, post, kind, record, credential, pending, since=0):
        # Manual and automatic checks share the same paced detail requests,
        # but never share the mutable record or delivery queue.
        async with self.detail_lock:
            await asyncio.sleep(1)
            started = int(time())
            request = liked if kind == 'like' else comments_by_diana
            result = await asyncio.wait_for(request(post, credential), REQUEST_TIMEOUT)
        if kind == 'like':
            if result is False:
                record['like_absent'] = started
            if result:
                stamp = int(time())
                earliest = max(post.published, record.get('like_absent', 0))
                self.record_activity(target, observe_like, post.id, earliest, stamp)
                # Reactions carry no timestamp. An existing like on an old
                # post is the baseline on the first successful read.
                if post.published > since or 'like' in record:
                    pending.append({'kind': kind, 'at': stamp, 'fields': post.fields(stamp)})
                record['liked'] = True
            return
        if result:
            self.record_activity(target, observe_comment, max(number(row['ctime']) for row in result), int(time()))
        for reply in result:
            seen = record.setdefault('seen', [])
            if number(reply['ctime']) <= since or reply_id(reply) in seen:
                continue
            stamp = int(time())
            fields = {
                **post.fields(stamp), '评论者': '嘉然今天吃什么', '正文': reply_body(reply, limit=None),
                '动作': '回复了评论' if number(reply.get('root')) else '发布了评论',
                '评论时间': event_time(reply['ctime'], stamp),
            }
            pending.append({'kind': kind, 'at': stamp, 'fields': fields})
            seen.append(reply_id(reply))

    async def test_report(self, credential, target, scan):
        cutoff = int(time()) - WINDOW
        logged_in = credential.has_sessdata()
        boundary = scan.get('published', 0)
        known = set(scan.get('ids', []))
        retry = scan.get('retry', {})
        floor = min([boundary] + [item['published'] for item in retry.values()
                                  if logged_in or 'comment' in item['kinds']])
        posts = await latest_posts(credential, cutoff, floor)
        if not posts:
            return '【手帐检测】未读到可见的手帐，请检查话题接口和登录状态。'
        # Track all IDs at the high-water second: several posts can share a timestamp.
        new = [post for post in posts.values() if post.published > boundary
               or (post.published == boundary and post.id not in known)]
        jobs = [(post, ['like', 'comment']) for post in new]
        pending = {}
        for identifier, item in retry.items():
            if not logged_in and item['kinds'] == ['like']:
                if item['published'] >= cutoff or identifier in posts:
                    pending[identifier] = item
            elif identifier in posts:
                jobs.append((posts[identifier], item['kinds']))
        if not jobs:
            scan['retry'] = pending
            hint = '可发 /jupiter_diary_result 重看上次有互动的结果。' if scan.get('report') else ''
            return '【手帐检测】暂无新发布的手帐。' + hint
        if new:
            newest = max(post.published for post in new)
            ids = known if newest == boundary else set()
            ids.update(post.id for post in new if post.published == newest)
            scan.update(published=newest, ids=sorted(ids))

        events = []
        checked = {'like': 0, 'comment': 0}
        limited = False
        unavailable = False
        for index, (post, kinds) in enumerate(jobs, 1):
            self.progress = f'正在检测第 {index}/{len(jobs)} 条手帐'
            remaining = []
            for kind in kinds:
                if post.count(kind) != 0:
                    if limited or (kind == 'like' and not logged_in):
                        remaining.append(kind)
                        continue
                    try:
                        await self.collect(target, post, kind, {}, credential, events)
                    except UnavailableList:
                        # An empty/hidden list was queried. Do not recheck it on
                        # every incremental scan just because it was not visible.
                        unavailable = True
                        continue
                    except Exception as error:
                        limited = CommentMonitor.rate_limited(error)
                        remaining.append(kind)
                        continue
                checked[kind] += 1
            if remaining:
                pending[post.id] = {'published': post.published, 'kinds': remaining}
        scan['retry'] = pending

        if boundary:
            lines = [f'【手帐检测】新增 {len(new)} 条手帐']
            if len(jobs) > len(new):
                lines.append(f'补查 {len(jobs) - len(new)} 条上次未完成的手帐')
        else:
            recent = sum(post.published >= cutoff for post in posts.values())
            lines = [f'【手帐检测】范围 {len(posts)} 条，其中近 72 小时 {recent} 条']
        if limited:
            lines.append('B 站限流，已停止本次检测。以下仅含已读到的结果。')
        for kind, label in [('like', '点赞'), ('comment', '评论')]:
            if kind == 'like' and not logged_in:
                lines.append('点赞未检测，请在「连接与凭证」填写 SESSDATA。')
                continue
            found = sum(event['kind'] == kind for event in events)
            total = sum(kind in kinds for _, kinds in jobs)
            if not total:
                continue
            unread = total - checked[kind]
            if checked[kind]:
                lines.append(f'嘉然{label} {found} 条' + (f'（另有 {unread} 条手帐未核实）' if unread else ''))
            else:
                lines.append(f'{label}未能核实')
        if unavailable or (not limited and any(logged_in or 'comment' in item['kinds'] for item in pending.values())):
            lines.append('部分列表不可读，请检查登录状态、接口或可见范围。')
        if events:
            return grouped_report('\n'.join(lines), events, 'manual')
        return '\n'.join(lines)

    async def flush(self, target, key, state):
        pending = state['pending']
        if not pending or ('last_sent' in state and time() - state['last_sent'] < DIGEST_INTERVAL):
            return
        await asyncio.wait_for(self.send(target, digest(self.config, pending)), REQUEST_TIMEOUT)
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
        # A switch enabled again starts a fresh baseline for that kind.
        for kind in since.keys() - state['since'].keys():
            for record in state['posts'].values():
                for field in (kind, kind + '_checked', kind + '_attempt', 'liked' if kind == 'like' else 'seen'):
                    record.pop(field, None)
        state['since'] = since
        for field in ('history', 'pending'):
            state[field] = [e for e in state[field] if e['at'] > now - HISTORY_TTL and e['kind'] in since]
        cutoff = now - WINDOW
        records = state['posts']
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
        # Keep older posts while they are still among the newest 200. A short
        # disappearance from the feed should not reset deduplication.
        for identifier, record in list(records.items()):
            if identifier not in posts and record.get('last_seen', record['published']) < cutoff:
                del records[identifier]
        jobs = []
        for post in posts.values():
            record = records.setdefault(post.id, {'published': post.published})
            record['last_seen'] = now
            for kind in since:
                if kind == 'like' and (missing_login or record.get('liked')):
                    continue
                count = post.count(kind)
                if count == 0:
                    if kind == 'like':
                        record['like_absent'] = now
                    record[kind] = 0
                    continue
                checked = record.get(kind + '_checked', 0)
                changed = kind not in record or record[kind] != count
                if changed or now - checked >= REFRESH:
                    jobs.append((not changed, record.get(kind + '_attempt', 0), -post.published, post.id, kind))

        # Changed counts first. Per-request timeouts keep large scans from being cut short.
        unavailable = set()
        errors = []
        try:
            for _, _, _, identifier, kind in sorted(jobs):
                post, record = posts[identifier], records[identifier]
                record[kind + '_attempt'] = now
                try:
                    await self.collect(target, post, kind, record, credential, state['pending'], since[kind])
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
        recent = sum(post.published >= cutoff for post in posts.values())
        status = [f'检查范围 {len(posts)} 条手帐（近 72 小时 {recent} 条）']
        if state['pending']:
            status.append(f"待合并推送 {len(state['pending'])} 条互动")
        if missing_login:
            status.append('点赞需要填写有效的 SESSDATA')
        if unavailable:
            status.append('、'.join(sorted(unavailable)) + '列表部分为空，请检查登录状态或可见范围')
        return ' · '.join(status)
