"""Interaction times are independent of delivery, cooldowns and the 24h digest."""
from datetime import datetime

from .activity_time import CHINA_TIME, event_time
from .comments import number


WINDOW = 72 * 3600
MIN_POSTS = 200


def observe_like(activity, identifier, earliest, detected):
    """Bound the latest observed like by the latest lower and upper bounds.

    The reaction list has no timestamp. Each post contributes only once,
    regardless of the order in which automatic and manual checks find it.
    """
    known = activity.get('likes', {})
    if identifier in known or not 0 < earliest <= detected:
        return activity
    known = {**known, identifier: earliest}
    # Keep deduplication IDs for at least the entire scan range, without
    # retaining an ever-growing list of posts on disk.
    if len(known) > MIN_POSTS:
        newest = set(sorted(known, key=int, reverse=True)[:MIN_POSTS])
        known = {key: stamp for key, stamp in known.items() if key in newest or stamp >= detected - WINDOW}
    return {
        **activity, 'likes': known,
        'like_after': max(activity.get('like_after', 0), earliest),
        'like_detected': max(activity.get('like_detected', 0), detected),
    }


def observe_comment(activity, published, now):
    if activity.get('comment', 0) < published <= now:
        return {**activity, 'comment': published}
    return activity


def from_previous_version(state, now):
    """Recover v0.8.1 observations before its short-lived history is pruned."""
    activity = {}
    for identifier, record in state.get('posts', {}).items():
        if record.get('liked'):
            checked = number(record.get('like_checked'))
            if checked <= now:
                activity = observe_like(activity, identifier, number(record.get('published')), checked)
    for event in state.get('history', []) + state.get('pending', []):
        if event.get('kind') != 'comment':
            continue
        try:
            posted = datetime.strptime(event['fields']['评论时间'], '%Y-%m-%d %H:%M:%S')
        except (KeyError, TypeError, ValueError):
            continue
        activity = observe_comment(activity, int(posted.replace(tzinfo=CHINA_TIME).timestamp()), now)
    return activity


def elapsed(seconds):
    seconds = max(0, seconds)
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    if days:
        return f'{days}天{hours}小时{minutes}分'
    if hours:
        return f'{hours}小时{minutes}分'
    if minutes:
        return f'{minutes}分{seconds}秒'
    return f'{seconds}秒'


def elapsed_range(earliest, latest, now):
    short, long = elapsed(now - latest), elapsed(now - earliest)
    return short if short == long else f'{short} ～ {long}'


def activity_report(activity, now):
    lines = ['【嘉心糖的手帐本 · 嘉然】北京时间']
    detected = activity.get('like_detected')
    comment = activity.get('comment')
    if detected and comment:
        interval = elapsed_range(max(activity['like_after'], comment), max(detected, comment), now)
        lines.append(f'距最近一次已记录互动：{interval}')
    if detected:
        lines.append(f"距上次点赞（估算）：{elapsed_range(activity['like_after'], detected, now)}")
        lines.append(f'最近发现新赞：{event_time(detected, now)}')
    else:
        lines.append('点赞：暂无记录')
    if comment:
        lines.append(f'距上次评论或回复：{elapsed(now - comment)}')
        lines.append(f'评论时间：{event_time(comment, now)}')
    else:
        lines.append('评论或回复：暂无记录')
    if not detected or not comment:
        lines.append('可用 /jupiter_diary_test 检查当前范围内的互动。')
    return '\n'.join(lines)
