"""One QQ merged message per diary report, with on-demand overflow pages."""
from dataclasses import dataclass

from astrbot.api.event import MessageChain
from astrbot.api.message_components import Node, Nodes, Plain


@dataclass
class DiaryReport:
    heading: str
    entries: list[str]
    source: str = 'manual'
    page: int = 1

    def command(self, page, forward):
        source = self.source if forward else self.source.removesuffix('_text') + '_text'
        suffix = '' if source == 'manual' else f' {source}'
        return f'/jupiter_diary_result {page}{suffix}'

    def pages(self, forward=True):
        # Leave room for the heading. Never silently drop a comment or post.
        limit, capacity, size = (80, 24000, 1200) if forward else (1, 900, 900)
        pages = [[]]
        used = 0
        for entry in self.entries:
            for start in range(0, len(entry), size):
                chunk = entry[start:start + size]
                if start:
                    chunk = '（续）\n' + chunk
                if pages[-1] and (len(pages[-1]) >= limit or used + len(chunk) > capacity):
                    pages.append([])
                    used = 0
                pages[-1].append(chunk)
                used += len(chunk)
        return pages

    def parts(self, forward=True):
        pages = self.pages(forward)
        if not 1 <= self.page <= len(pages):
            return [f'请填写 1 至 {len(pages)} 的页码。']
        title = self.heading
        if len(pages) > 1:
            title += f'\n第 {self.page}/{len(pages)} 页'
            if self.page < len(pages):
                title += f' · 下一页 {self.command(self.page + 1, forward)}'
        return [title, *pages[self.page - 1]]

    def chain(self, uin):
        parts = self.parts()
        if len(parts) == 1:
            return MessageChain().message(parts[0])
        nodes = [Node(uin=str(uin), name='Jupiter', content=[Plain(text)]) for text in parts]
        return MessageChain(chain=[Nodes(nodes=nodes)])

    def plain(self):
        return MessageChain().message('\n\n'.join(self.parts(forward=False)))


def grouped_report(heading, events, source):
    grouped = {}
    for event in events:
        fields = event['fields']
        row = grouped.setdefault(fields['链接'], {'author': fields['作者'], 'like': False, 'comments': []})
        if event['kind'] == 'like':
            row['like'] = True
        else:
            row['comments'].append(fields)

    entries = []
    rows = sorted(grouped.items(), key=lambda pair: not pair[1]['comments'])
    for index, (link, row) in enumerate(rows, 1):
        actions = ['点赞'] if row['like'] else []
        if row['comments']:
            actions.append(f"评论 {len(row['comments'])} 条")
        lines = [f"{index}. {row['author']} · {'、'.join(actions)}"]
        for comment in row['comments']:
            action = '回复' if comment['动作'] == '回复了评论' else '评论'
            lines.append(f"{action} · {comment['评论时间']}\n{comment['正文']}")
        lines.append(link)
        entries.append('\n'.join(lines))
    return DiaryReport(f'{heading}\n共 {len(entries)} 条手帐', entries, source)
