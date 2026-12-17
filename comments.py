import asyncio
from dataclasses import dataclass
from time import time

from bilibili_api import comment, user

from .activity_time import event_time
from .templates import render


RECENT_WORKS = 3
COMMENT_INTERVAL = 300
MIN_COMMENT_INTERVAL = 120


def mapping(value):
    return value if isinstance(value, dict) else {}


def number(value):
    value = str(value)
    return int(value) if len(value) <= 20 and value.isascii() and value.isdecimal() else 0


@dataclass(frozen=True)
class Work:
    kind: comment.CommentResourceType
    oid: int
    owner: str
    title: str
    published: int
    link: str = ''

    @property
    def key(self):
        return f'{self.kind.value}:{self.oid}'


def dynamic_title(item, oid):
    modules = mapping(item.get('modules'))
    dynamic = mapping(modules.get('module_dynamic'))
    major = mapping(dynamic.get('major'))
    title = (
        mapping(major.get('archive')).get('title')
        or mapping(major.get('article')).get('title')
        or mapping(major.get('opus')).get('title')
        or mapping(dynamic.get('desc')).get('text')
        or mapping(mapping(major.get('opus')).get('summary')).get('text')
        or f'动态 {item.get("id_str") or oid}'
    )
    return ' '.join(str(title).split())[:80]


def dynamic_works(data, uid):
    items = data.get('items')
    if items is None and 'items' in data:
        return []
    if not isinstance(items, list):
        raise ValueError('动态列表返回格式异常')
    works = []
    for item in map(mapping, items):
        modules = mapping(item.get('modules'))
        author = mapping(modules.get('module_author'))
        if number(author.get('mid')) != uid:
            continue
        basic = mapping(item.get('basic'))
        comment_type = number(basic.get('comment_type'))
        if comment_type not in {1, 11, 12, 17}:
            continue
        oid = number(basic.get('comment_id_str') or basic.get('rid_str'))
        if not oid:
            continue
        dynamic_id = number(item.get('id_str'))
        works.append(Work(
            comment.CommentResourceType(comment_type), oid, str(author.get('name') or uid),
            dynamic_title(item, oid), number(author.get('pub_ts')),
            f'https://t.bilibili.com/{dynamic_id}' if dynamic_id else '',
        ))
    works.sort(key=lambda work: work.published, reverse=True)
    drafts = [work for work in works if work.kind != comment.CommentResourceType.VIDEO][:RECENT_WORKS]
    videos = [work for work in works if work.kind == comment.CommentResourceType.VIDEO][:RECENT_WORKS]
    return drafts + videos


def video_works(data, uid):
    items = mapping(data.get('list')).get('vlist')
    if not isinstance(items, list):
        raise ValueError('视频投稿列表返回格式异常')
    return [
        Work(comment.CommentResourceType.VIDEO, oid, str(item.get('author') or uid),
             ' '.join(str(item.get('title') or f'视频 {oid}').split())[:80], number(item.get('created')),
             f'https://www.bilibili.com/video/av{oid}')
        for item in map(mapping, items[:RECENT_WORKS])
        if (oid := number(item.get('aid'))) and number(item.get('mid')) in {0, uid}
    ]


def reply_id(reply):
    return number(reply.get('rpid_str') or reply.get('rpid'))


def reply_author(reply):
    member = mapping(reply.get('member'))
    return str(member.get('uname') or member.get('mid') or reply.get('mid') or '用户')[:80]


def reply_body(reply, limit=500):
    return str(mapping(reply.get('content')).get('message') or '（评论无文字）')[:limit]


def read_replies(data):
    if not isinstance(data, dict) or 'replies' not in data:
        raise ValueError('评论列表返回格式异常')
    rows = data['replies']
    if rows is not None and not isinstance(rows, list):
        raise ValueError('评论列表返回格式异常')
    upper = mapping(data.get('upper'))
    top = mapping(data.get('top'))
    if 'top' not in data and 'top' not in upper:
        raise ValueError('评论区未返回置顶状态')
    pinned = mapping(upper.get('top')) or mapping(top.get('upper'))
    if not pinned and reply_id(top):
        pinned = top
    if pinned and not reply_id(pinned):
        raise ValueError('置顶评论未返回有效 ID')
    ordinary = list(map(mapping, rows or []))
    replies = ordinary + [pinned]
    for parent in ordinary:
        if isinstance(parent.get('replies'), list):
            replies.extend(map(mapping, parent['replies']))
    return pinned, [reply for reply in replies if reply_id(reply)]


class CommentMonitor:
    def __init__(self, config, send, save_state):
        self.config = config
        self.send = send
        self.save_state = save_state

    async def check(self, credential, target, uid, key, previous):
        account = user.User(uid, credential=credential)
        works = {}
        errors = []
        for fetch, parse in ((account.get_dynamics_new, dynamic_works), (lambda: account.get_videos(ps=RECENT_WORKS), video_works)):
            try:
                works.update((work.key, work) for work in parse(await fetch(), uid))
            except Exception as error:
                if self.rate_limited(error):
                    raise
                errors.append(error)
            await asyncio.sleep(1)
        if len(errors) == 2:
            raise errors[0]
        ordered = sorted(works.values(), key=lambda work: work.published, reverse=True)
        selected_videos = 0
        info = {'started': previous['started'], 'works': dict(previous['works'])} if previous else {
            'started': int(time()), 'works': {},
        }
        if previous is None:
            self.save_state(key, {'started': info['started'], 'works': {}})
        for work in ordered:
            if work.kind == comment.CommentResourceType.VIDEO:
                selected_videos += 1
                if selected_videos > RECENT_WORKS:
                    continue
            try:
                result = await comment.get_comments(work.oid, work.kind, credential=credential)
                await self.check_work(target, uid, key, info, work, result)
            except Exception as error:
                code = getattr(error, 'code', None)
                if self.rate_limited(error):
                    raise
                if code != 12002:
                    errors.append(error)
            await asyncio.sleep(1)
        if errors:
            raise errors[0]

    @staticmethod
    def rate_limited(error):
        return (getattr(error, 'code', None) in {-352, -412, -509, 412, 429}
                or getattr(error, 'status', None) in {412, 429})

    async def check_work(self, target, uid, key, info, work, result):
        pinned, replies = read_replies(result)
        pinned_id = reply_id(pinned)
        started = info['started']
        current = info['works'].get(work.key)
        # Suppress history on the first check of an existing work. A work published
        # after monitoring began can already contain new comments when discovered.
        baseline = current is None and work.published <= started
        current = current or {'pin': 0, 'seen': []}
        seen = set(current['seen'])
        timely = {
            reply_id(reply): reply for reply in replies
            if number(reply.get('mid') or mapping(reply.get('member')).get('mid')) == uid
            and number(reply.get('ctime')) > started
        }

        def record(pin):
            info['works'].pop(work.key, None)
            info['works'][work.key] = {'pin': pin, 'seen': sorted(seen)[-200:]}
            while len(info['works']) > 60:
                del info['works'][next(iter(info['works']))]
            self.save_state(key, {'started': started, 'works': dict(info['works'])})

        if baseline:
            seen.update(timely)
            record(pinned_id)
            return
        now = time()
        fields = {'作者': work.owner, '作品标题': work.title, '链接': work.link, '检测时间': event_time(now, now)}
        if pinned_id != current['pin']:
            if self.config.get('notify_pinned_comments'):
                if pinned_id:
                    action = '更换了置顶评论' if current['pin'] else '出现了置顶评论'
                    posted = number(pinned.get('ctime'))
                    stamp = event_time(posted, now) if posted else ''
                    text = render(self.config, 'pinned', {
                        **fields, '动作': action, '评论者': reply_author(pinned), '正文': reply_body(pinned),
                        '评论时间': stamp, '评论时间行': f'\n评论时间：{stamp}' if stamp else '',
                    })
                    await self.send(target, text)
                    seen.add(pinned_id)
                else:
                    await self.send(target, render(self.config, 'unpinned', fields))
            record(pinned_id)
        elif work.key not in info['works']:
            record(pinned_id)

        for identifier, reply in sorted(timely.items()):
            if identifier in seen:
                continue
            if self.config.get('notify_own_comments'):
                stamp = event_time(reply.get('ctime'), now)
                action = '回复了评论' if number(reply.get('root')) else '发布了评论'
                await self.send(target, render(self.config, 'comment', {
                    **fields, '动作': action, '评论者': reply_author(reply), '正文': reply_body(reply), '评论时间': stamp,
                }))
            seen.add(identifier)
            record(pinned_id)
