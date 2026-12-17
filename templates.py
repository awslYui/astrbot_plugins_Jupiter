import re
from dataclasses import dataclass


TOKEN = re.compile(r'\{([a-zA-Z0-9_\u4e00-\u9fff]+)\}')
MAX_TEMPLATE_LENGTH = 2000
DEFAULT_PREFIX = '【{主播名}直播间】'


@dataclass(frozen=True)
class Template:
    name: str
    default: str
    example: dict
    room: bool = False


ROOM_EXAMPLE = {'前缀': '【嘉然直播间】', '主播名': '嘉然', '房间号': '22637261',
                '房间链接': 'https://live.bilibili.com/22637261', '时间': '2026-12-09 19:33:14'}
COMMENT_EXAMPLE = {'作者': '嘉然今天吃什么', '作品标题': '一条动态', '链接': 'https://t.bilibili.com/123456',
                   '检测时间': '2026-12-09 19:35:00'}
REPLY_EXAMPLE = {'评论者': '嘉然今天吃什么', '评论时间': '2026-12-09 19:33:14', '正文': '你好！'}

DIARY_EXAMPLE = {**COMMENT_EXAMPLE, '作者': '嘉心糖', '作品标题': '今天的手帐', '话题': '嘉心糖的手帐本',
                 'UID': '672328094', '用户名': '嘉然今天吃什么'}

TEMPLATES = {
    'diary_like': Template('嘉然点赞手帐', '【{话题}】嘉然点赞了 {作者} 的动态\n{作品标题}\n检测时间：{检测时间}\n{链接}',
                           DIARY_EXAMPLE),
    'diary_comment': Template('嘉然评论手帐', '【{话题}】嘉然在 {作者} 的动态下{动作}：\n{正文}\n评论时间：{评论时间}\n{链接}',
                              {**DIARY_EXAMPLE, **REPLY_EXAMPLE, '动作': '发布了评论'}),
    'danmaku': Template('弹幕', '{前缀}{用户名}：{正文}',
                       {'用户名': '示例用户', 'UID': '12345', '正文': '测试'}, room=True),
    'room_entry': Template('进房提醒', '{前缀}{用户名} 进入直播间\n时间：{时间}',
                          {'用户名': '嘉然今天吃什么', 'UID': '672328094'}, room=True),
    'live_start': Template('开播提醒', '{前缀}开播了', {}, room=True),
    'live_end': Template('下播提醒', '{前缀}下播了', {}, room=True),
    'superchat': Template('醒目留言', '{前缀}醒目留言 · {用户名}：{正文}',
                          {'用户名': '示例用户', '正文': '你好！'}, room=True),
    'gift': Template('礼物提醒', '{前缀}{用户名} 赠送 {礼物名} ×{数量}（¥{金额}）',
                     {'用户名': '示例用户', '礼物名': '小花', '数量': '2', '金额': '10'}, room=True),
    'comment': Template('本人评论', '{评论者}于{评论时间}在{作者}的《{作品标题}》评论区{动作}：\n{正文}',
                        {**COMMENT_EXAMPLE, **REPLY_EXAMPLE, '动作': '发布了评论'}),
    'pinned': Template('置顶评论新增或更换',
                       '{作者}的《{作品标题}》评论区{动作}\n{评论者}：{正文}{评论时间行}\n检测时间：{检测时间}',
                       {**COMMENT_EXAMPLE, **REPLY_EXAMPLE, '动作': '更换了置顶评论',
                        '评论时间行': '\n评论时间：2026-12-09 19:33:14'}),
    'unpinned': Template('置顶评论移除', '{作者}的《{作品标题}》评论区的置顶评论已移除\n检测时间：{检测时间}',
                         COMMENT_EXAMPLE),
    'dynamic': Template('B 站动态', '【Jupiter · B 站动态】{作者}\n{正文}\n{链接}',
                        {'作者': '嘉然今天吃什么', '正文': '发布了新动态', '链接': 'https://t.bilibili.com/123456'}),
    'feed': Template('RSS 订阅', '【Jupiter · {订阅源}】{标题}{摘要行}{链接行}',
                     {'订阅源': '示例订阅', '标题': '新条目', '摘要': '这里是摘要', '链接': 'https://example.com/item',
                      '摘要行': '\n这里是摘要', '链接行': '\nhttps://example.com/item'}),
}


def template_metadata():
    return {
        key: {'name': spec.name, 'default': spec.default, 'room': spec.room,
              'example': {**(ROOM_EXAMPLE if spec.room else {}), **spec.example}}
        for key, spec in TEMPLATES.items()
    }


def template_fields(key):
    spec = TEMPLATES[key]
    return spec.example.keys() | (ROOM_EXAMPLE.keys() if spec.room else set())


def substitute(template, values):
    # One pass: placeholders in a message body or username stay verbatim.
    return TOKEN.sub(lambda match: str(values.get(match[1], match[0])), template)


def validate_template(template, fields, name):
    if not isinstance(template, str) or len(template) > MAX_TEMPLATE_LENGTH:
        raise ValueError(f'{name}模板需要填写 2000 字以内的文本')
    invalid = set(TOKEN.findall(template)) - set(fields)
    if invalid:
        names = '、'.join(f'{{{field}}}' for field in sorted(invalid))
        raise ValueError(f'{name}模板不支持变量 {names}')
    return template if template.strip() else ''


def validate_templates(templates):
    if not isinstance(templates, dict) or templates.keys() - TEMPLATES.keys():
        raise ValueError('推送模板包含无法识别的消息类型')
    return {
        key: value for key, template in templates.items()
        if (value := validate_template(template, template_fields(key), TEMPLATES[key].name))
    }


def configured_template(config, key):
    templates = config.get('message_templates')
    value = templates.get(key) if isinstance(templates, dict) else None
    if (isinstance(value, str) and value.strip() and len(value) <= MAX_TEMPLATE_LENGTH
            and set(TOKEN.findall(value)) <= template_fields(key)):
        return value
    return TEMPLATES[key].default


def render(config, key, values):
    text = substitute(configured_template(config, key), values)
    return text if text.strip() else substitute(TEMPLATES[key].default, values)
