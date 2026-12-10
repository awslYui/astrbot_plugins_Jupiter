(() => {
  'use strict';

  const byId = (id) => document.getElementById(id);
  const tag = (name, props = {}) => Object.assign(document.createElement(name), props);
  const token = /\{([a-zA-Z0-9_\u4e00-\u9fff]+)\}/g;

  function labeled(name, control) {
    const label = tag('label', { className: 'rule-label' });
    if (name) control.setAttribute('aria-label', name);
    label.append(tag('span', { textContent: name }), control);
    return label;
  }

  function options(select, entries) {
    select.replaceChildren(...Object.entries(entries).map(([key, label]) => new Option(label, key)));
  }

  function integer(input) {
    return input.value === '' ? null : Number(input.value);
  }

  function makeId() {
    const bytes = crypto.getRandomValues(new Uint8Array(12));
    return Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('');
  }

  window.jupiterRules = (markDirty) => {
    const list = byId('rules-list');
    let catalog = {};
    let saved = new Set();
    let cards = [];

    function updateEmpty() {
      byId('rules-empty').hidden = cards.length > 0;
    }

    function createCard(initial) {
      const id = initial.id || makeId();
      const card = tag('details', { className: 'rule-card', open: !initial.id });
      const title = tag('strong');
      const status = tag('span', { className: 'rule-status' });
      const summary = tag('summary');
      summary.append(title, status);
      const form = tag('div', { className: 'rule-form' });
      const basic = tag('div', { className: 'rule-grid' });
      const details = tag('div', { className: 'rule-options' });
      const name = tag('input', { type: 'text', maxLength: 80, value: initial.name || '' });
      const kind = tag('select');
      options(kind, Object.fromEntries(Object.entries(catalog).map(([key, spec]) => [key, spec.label])));
      if (Object.hasOwn(catalog, initial.kind)) kind.value = initial.kind;
      const target = tag('input', { type: 'text', maxLength: 32, value: initial.target || '' });
      const targetLabel = labeled('', target);
      const enabled = tag('input', { type: 'checkbox', checked: initial.enabled !== false });
      basic.append(labeled('规则名称', name), labeled('监测类型', kind), targetLabel, labeled('启用规则', enabled));

      const template = tag('textarea', { rows: 3, maxLength: 2000, value: initial.template || '' });
      const variables = tag('div', { className: 'template-variables' });
      const preview = tag('output');
      const warning = tag('p', { className: 'hint rule-warning', hidden: true });
      const previewBox = tag('div', { className: 'notification-preview' });
      previewBox.append(tag('span', { textContent: '预览 · 示例数据' }), preview, warning);
      const remove = tag('button', { type: 'button', textContent: '删除此规则' });
      const reset = tag('button', { type: 'button', textContent: '恢复规则默认模板' });
      const buttons = tag('div', { className: 'rule-buttons' });
      buttons.append(reset, remove);
      form.append(basic, details, labeled('此规则的推送模板', template), variables, previewBox, buttons);
      card.append(summary, form);

      let collectOptions;
      function refreshTitle() {
        title.textContent = name.value.trim() || catalog[kind.value].label;
      }
      function refreshPreview() {
        const spec = catalog[kind.value];
        const values = { ...spec.example, 规则名: name.value.trim() || spec.label, 对象: target.value.trim() || spec.example.对象 };
        if (kind.value === 'room' || kind.value === 'event') {
          values.链接 = 'https://live.bilibili.com/' + values.对象;
          if (kind.value === 'event') values.房间号 = values.对象;
        }
        if (kind.value === 'event') {
          const event = details.querySelector('[data-rule-event]');
          if (event) {
            values.事件 = spec.events[event.value];
            if (event.value !== 'danmaku') values.正文 = spec.events[event.value];
          }
        } else if (spec.fields) {
          const first = details.querySelector('input[data-rule-field]:checked');
          if (first) {
            values.字段 = spec.fields[first.value];
            if (spec.numeric.includes(first.value)) {
              Object.assign(values, { 旧值: '1200', 新值: '1300', 变化量: '100' });
            } else if (kind.value !== 'room' || first.value !== 'title') {
              Object.assign(values, { 旧值: '修改前', 新值: '修改后' });
            }
          }
        }
        const source = template.value.trim() ? template.value : spec.default;
        const invalid = new Set();
        const rendered = source.replace(token, (match, field) => {
          if (Object.hasOwn(values, field)) return values[field];
          invalid.add(match);
          return match;
        });
        preview.textContent = rendered.trim() ? rendered : spec.default.replace(token, (_, field) => values[field]);
        warning.hidden = invalid.size === 0;
        warning.textContent = invalid.size ? '不支持的变量 ' + [...invalid].join('、') : '';
      }
      function rebuild(data) {
        const spec = catalog[kind.value];
        targetLabel.firstElementChild.textContent = spec.target;
        target.setAttribute('aria-label', spec.target);
        template.placeholder = spec.default;
        details.replaceChildren();
        const grid = tag('div', { className: 'rule-grid' });
        if (kind.value === 'event') {
          const event = tag('select');
          event.dataset.ruleEvent = '';
          options(event, spec.events);
          event.value = Object.hasOwn(spec.events, data.event) ? data.event : 'danmaku';
          const scope = tag('select');
          options(scope, { all: '所有可见用户', followed: '全局关注用户', custom: '指定 UID' });
          scope.value = ['all', 'followed', 'custom'].includes(data.scope) ? data.scope : 'all';
          const uids = tag('input', { type: 'text', value: (data.uids || []).join(', ') });
          const uidLabel = labeled('指定 UID（逗号分隔）', uids);
          const keyword = tag('input', { type: 'text', maxLength: 200, value: data.keyword || '' });
          const cooldown = tag('input', { type: 'number', min: 0, max: 86400, value: data.cooldown ?? 0 });
          const amount = tag('input', { type: 'number', min: 0, max: 1000000, value: data.min_amount ?? 0 });
          const amountLabel = labeled('最低金额（元）', amount);
          const showFilters = () => {
            uidLabel.hidden = scope.value !== 'custom';
            amountLabel.hidden = !['gift', 'guard', 'superchat'].includes(event.value);
          };
          scope.addEventListener('change', showFilters);
          event.addEventListener('change', showFilters);
          showFilters();
          grid.append(labeled('事件', event), labeled('用户范围', scope), uidLabel,
                      labeled('正文包含关键词', keyword), labeled('规则冷却（秒）', cooldown), amountLabel);
          details.append(tag('p', { className: 'hint', textContent: '仅匹配「监听与订阅」已添加的房间。房间号留空匹配全部监听房间。' }));
          collectOptions = () => ({
            event: event.value, scope: scope.value, uids: uidLabel.hidden ? [] : uids.value.split(/[\s,，]+/).filter(Boolean),
            keyword: keyword.value, cooldown: integer(cooldown), min_amount: amountLabel.hidden ? 0 : integer(amount),
          });
        } else {
          const interval = tag('input', { type: 'number', min: spec.minimum, max: 86400, value: data.interval ?? Math.max(60, spec.minimum) });
          grid.append(labeled('检查间隔（秒）', interval));
          if (spec.fields) {
            const fields = tag('fieldset', { className: 'rule-fields' });
            fields.append(tag('legend', { textContent: '监测字段' }));
            const selected = new Set(data.fields || [Object.keys(spec.fields)[0]]);
            for (const [field, label] of Object.entries(spec.fields)) {
              const checkbox = tag('input', { type: 'checkbox', value: field, checked: selected.has(field) });
              checkbox.dataset.ruleField = '';
              fields.append(labeled(label, checkbox));
            }
            const delta = tag('input', { type: 'number', min: 1, max: 1000000000, value: data.delta ?? 1 });
            const deltaLabel = labeled('数值最小变化量', delta);
            const selectedFields = () => Array.from(fields.querySelectorAll('input:checked'), (input) => input.value);
            const showDelta = () => { deltaLabel.hidden = !selectedFields().some((field) => spec.numeric.includes(field)); };
            fields.addEventListener('change', showDelta);
            showDelta();
            grid.append(deltaLabel);
            details.append(fields);
            collectOptions = () => ({ interval: integer(interval), fields: selectedFields(), delta: deltaLabel.hidden ? 1 : integer(delta) });
          } else {
            collectOptions = () => ({ interval: integer(interval) });
          }
        }
        details.append(grid);
        variables.replaceChildren(...Object.keys(spec.example).map((key) => {
          const button = tag('button', { type: 'button', textContent: '{' + key + '}' });
          button.addEventListener('click', () => {
            const length = template.value.length - (template.selectionEnd - template.selectionStart) + button.textContent.length;
            if (length > template.maxLength) return;
            template.setRangeText(button.textContent, template.selectionStart, template.selectionEnd, 'end');
            template.focus();
            refreshPreview();
            markDirty();
          });
          return button;
        }));
        refreshTitle();
        refreshPreview();
      }

      const entry = {
        id, kind: () => kind.value, enabled: () => enabled.checked, element: card, status,
        collect: () => ({
          id, name: name.value.trim(), kind: kind.value, target: target.value.trim(),
          enabled: enabled.checked, template: template.value, ...collectOptions(),
        }),
      };
      kind.addEventListener('change', () => {
        target.value = '';
        template.value = '';
        rebuild({});
      });
      form.addEventListener('input', () => { refreshTitle(); refreshPreview(); });
      form.addEventListener('change', refreshPreview);
      reset.addEventListener('click', () => { template.value = ''; refreshPreview(); markDirty(); });
      remove.addEventListener('click', () => {
        cards = cards.filter((item) => item !== entry);
        card.remove();
        updateEmpty();
        markDirty();
      });
      rebuild(initial);
      return entry;
    }

    byId('rule-add').addEventListener('click', () => {
      if (!Object.keys(catalog).length || cards.length >= 100) return;
      const card = createCard({ kind: 'room', name: '直播间标题', fields: ['title'] });
      cards.push(card);
      list.append(card.element);
      card.element.querySelector('input[type=text]').focus();
      updateEmpty();
      markDirty();
    });

    return {
      load(newCatalog, rules) {
        catalog = newCatalog;
        cards = (Array.isArray(rules) ? rules : [])
          .filter((rule) => rule && Object.hasOwn(catalog, rule.kind)).map(createCard);
        saved = new Set(cards.map((card) => card.id));
        list.replaceChildren(...cards.map((card) => card.element));
        updateEmpty();
      },
      collect: () => cards.map((card) => card.collect()),
      status(values) {
        for (const card of cards) {
          card.status.textContent = !card.enabled() ? '已停用' : !saved.has(card.id) ? '待保存'
            : values[card.id] || (card.kind() === 'event' ? '等待事件' : '等待首次检查');
        }
      },
    };
  };
})();
