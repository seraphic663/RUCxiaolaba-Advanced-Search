function updateThemeButton() {
  var dark = document.documentElement.getAttribute('data-theme') === 'dark';
  document.querySelectorAll('.theme-icon').forEach(function(icon) {
    icon.textContent = dark ? '☀' : '☾';
  });
  document.querySelectorAll('.theme-toggle').forEach(function(button) {
    var label = dark ? '切换浅色模式' : '切换深色模式';
    button.setAttribute('aria-label', label);
    button.setAttribute('title', label);
  });
}

function toggleTheme() {
  var dark = document.documentElement.getAttribute('data-theme') === 'dark';
  var next = dark ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', next);
  localStorage.setItem('rucxlb-theme', next);
  updateThemeButton();
}

window.addEventListener('storage', function(event) {
  if (event.key !== 'rucxlb-theme') return;
  document.documentElement.setAttribute('data-theme', event.newValue === 'dark' ? 'dark' : 'light');
  updateThemeButton();
});

function escapeHtml(text) {
  return String(text ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function createTextHighlighter(keywords, mode = 'contains') {
  var terms = keywords.filter(Boolean).sort((a, b) => b.length - a.length)
    .map(word => word.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
  var pattern = '(' + terms.join('|') + ')';
  if (mode === 'exact') pattern = '^' + pattern + '$';
  var regex = terms.length ? new RegExp(pattern, 'i') : null;

  return function(text, {hideUnmatched = false} = {}) {
    var parts = regex ? String(text ?? '').split(regex) : [text];
    if (parts.length === 1) return hideUnmatched ? '' : escapeHtml(text);
    return parts.map(function(part, index) {
      var escaped = escapeHtml(part);
      return index % 2 ? '<mark>' + escaped + '</mark>' : escaped;
    }).join('');
  };
}

var SETTINGS_KEY = 'rucxlb-ui-settings';
var DEFAULT_SETTINGS = {
  pageSize: 50,
  truncateLen: 140,
  commentLimit: 50,
  showStats: true,
  compactMode: false
};

function loadSettings() {
  try {
    var raw = JSON.parse(localStorage.getItem(SETTINGS_KEY) || '{}');
    return Object.assign({}, DEFAULT_SETTINGS, raw);
  } catch (e) {
    return Object.assign({}, DEFAULT_SETTINGS);
  }
}

var uiSettings = loadSettings();

function normalizeSettings(settings) {
  settings.pageSize = [20, 50, 100].indexOf(Number(settings.pageSize)) >= 0 ? Number(settings.pageSize) : 50;
  settings.truncateLen = [0, 100, 140, 200].indexOf(Number(settings.truncateLen)) >= 0 ? Number(settings.truncateLen) : 140;
  settings.commentLimit = [0, 20, 50].indexOf(Number(settings.commentLimit)) >= 0 ? Number(settings.commentLimit) : 50;
  settings.showStats = settings.showStats !== false;
  settings.compactMode = settings.compactMode === true;
  return settings;
}

function applySettings() {
  uiSettings = normalizeSettings(uiSettings);
  PAGE_SIZE = uiSettings.pageSize;
  TRUNCATE_LEN = uiSettings.truncateLen;
  document.documentElement.classList.toggle('compact-mode', uiSettings.compactMode);
  document.documentElement.classList.toggle('hide-stats', !uiSettings.showStats);
}

function openSettings() {
  uiSettings = normalizeSettings(loadSettings());
  document.getElementById('set-page-size').value = String(uiSettings.pageSize);
  document.getElementById('set-truncate-len').value = String(uiSettings.truncateLen);
  document.getElementById('set-comment-limit').value = String(uiSettings.commentLimit);
  document.getElementById('set-show-stats').checked = uiSettings.showStats;
  document.getElementById('set-compact-mode').checked = uiSettings.compactMode;
  document.getElementById('settings-backdrop').classList.add('open');
  if (typeof onSettingsOpened === 'function') onSettingsOpened();
}

function closeSettings() {
  document.getElementById('settings-backdrop').classList.remove('open');
}

function saveSettings() {
  uiSettings = normalizeSettings({
    pageSize: Number(document.getElementById('set-page-size').value),
    truncateLen: Number(document.getElementById('set-truncate-len').value),
    commentLimit: Number(document.getElementById('set-comment-limit').value),
    showStats: document.getElementById('set-show-stats').checked,
    compactMode: document.getElementById('set-compact-mode').checked
  });
  localStorage.setItem(SETTINGS_KEY, JSON.stringify(uiSettings));
  applySettings();
  closeSettings();
  if (typeof onUiSettingsSaved === 'function') onUiSettingsSaved();
}

function getDateFilterParams() {
  var root = document.getElementById('date-filter');
  if (!root) return [];
  var from = root.dataset.from || '';
  var to = root.dataset.to || '';
  if (from || to) {
    var range = [];
    if (from) range.push('from=' + encodeURIComponent(from));
    if (to) range.push('to=' + encodeURIComponent(to));
    return range;
  }
  var preset = root.dataset.preset || '';
  return preset ? ['date=' + encodeURIComponent(preset)] : [];
}

function setupDateFilter(onChange) {
  var root = document.getElementById('date-filter');
  var panel = document.getElementById('date-range-panel');
  if (!root || !panel) return;

  var trigger = document.getElementById('date-filter-trigger');
  var summary = document.getElementById('date-filter-summary');
  var fromInput = document.getElementById('date-from');
  var toInput = document.getElementById('date-to');
  var error = document.getElementById('date-range-error');

  function closePanel(restoreFocus) {
    panel.hidden = true;
    trigger.setAttribute('aria-expanded', 'false');
    if (restoreFocus) trigger.focus();
  }

  function updateView() {
    var from = root.dataset.from || '';
    var to = root.dataset.to || '';
    var preset = root.dataset.preset || '';
    if (from && to) summary.textContent = from + ' – ' + to;
    else if (from) summary.textContent = from + ' 起';
    else if (to) summary.textContent = '截至 ' + to;
    else {
      var active = panel.querySelector('[data-date-preset="' + preset + '"]');
      summary.textContent = active ? active.textContent.trim() : '不限时间';
    }

    panel.querySelectorAll('[data-date-preset]').forEach(function(button) {
      var activePreset = button.getAttribute('data-date-preset') || '';
      var active = !from && !to && activePreset === preset;
      button.classList.toggle('active', active);
      button.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
  }

  trigger.addEventListener('click', function() {
    var opening = panel.hidden;
    if (opening) {
      fromInput.value = root.dataset.from || '';
      toInput.value = root.dataset.to || '';
      error.textContent = '';
    }
    panel.hidden = !opening;
    trigger.setAttribute('aria-expanded', opening ? 'true' : 'false');
  });

  panel.querySelectorAll('[data-date-preset]').forEach(function(button) {
    button.addEventListener('click', function() {
      root.dataset.from = '';
      root.dataset.to = '';
      root.dataset.preset = button.getAttribute('data-date-preset') || '';
      fromInput.value = '';
      toInput.value = '';
      error.textContent = '';
      updateView();
      closePanel(false);
      if (typeof onChange === 'function') onChange();
    });
  });

  document.getElementById('date-range-apply').addEventListener('click', function() {
    var from = fromInput.value;
    var to = toInput.value;
    error.textContent = '';
    if (!from && !to) {
      error.textContent = '请至少选择一个日期';
      return;
    }
    if (from && to && from > to) {
      error.textContent = '开始日期不能晚于结束日期';
      return;
    }
    root.dataset.from = from;
    root.dataset.to = to;
    root.dataset.preset = '';
    updateView();
    closePanel(false);
    if (typeof onChange === 'function') onChange();
  });

  document.getElementById('date-range-clear').addEventListener('click', function() {
    root.dataset.from = '';
    root.dataset.to = '';
    root.dataset.preset = '';
    fromInput.value = '';
    toInput.value = '';
    error.textContent = '';
    updateView();
    closePanel(false);
    if (typeof onChange === 'function') onChange();
  });

  document.getElementById('date-range-close').addEventListener('click', function() {
    closePanel(true);
  });

  document.addEventListener('click', function(event) {
    if (!panel.hidden && !root.contains(event.target) && !panel.contains(event.target)) {
      closePanel(false);
    }
  });
  document.addEventListener('keydown', function(event) {
    if (event.key === 'Escape' && !panel.hidden) closePanel(true);
  });
  updateView();
}

function renderVoteBlock(post) {
  var vote = post && post.media && typeof post.media === 'object' ? post.media.vote : null;
  if (!vote || typeof vote !== 'object' || !Array.isArray(vote.options) || !vote.options.length) {
    return '';
  }
  var options = vote.options.filter(function(opt) {
    return opt && typeof opt === 'object' && String(opt.content || '').trim();
  });
  if (!options.length) return '';

  var total = Number(vote.total_count);
  if (!isFinite(total) || total < 0) total = 0;
  if (total === 0) {
    options.forEach(function(opt) {
      var c = Number(opt.vote_count);
      if (isFinite(c) && c > 0) total += c;
    });
  }

  var voteType = Number(vote.vote_type);
  var badgeText = voteType === 2 ? '多选投票' : (voteType === 1 ? '单选投票' : '投票');
  var title = String(vote.title || '').trim();
  var postContent = String(post.content || '').trim();
  var showTitle = title && title !== postContent;

  var rowsHtml = options.map(function(opt) {
    var count = Number(opt.vote_count);
    if (!isFinite(count) || count < 0) count = 0;
    var pct = parseFloat(opt.vote_percent);
    if (!isFinite(pct)) {
      pct = total > 0 ? Math.round((count / total) * 100) : 0;
    }
    pct = Math.max(0, Math.min(100, pct));
    var statText = String(opt.vote_show_text || '').trim() || (count + '人(' + pct + '%)');
    return '<div class="vote-option">' +
      '<div class="vote-option-bar" style="width:' + pct + '%"></div>' +
      '<span class="vote-option-label">' + escapeHtml(opt.content) + '</span>' +
      '<span class="vote-option-stat">' + escapeHtml(statText) + '</span>' +
    '</div>';
  }).join('');

  return '<div class="vote-card" onclick="event.stopPropagation()">' +
    '<div class="vote-header">' +
      '<span class="vote-badge">' + badgeText + '</span>' +
      (showTitle ? '<span class="vote-title">' + escapeHtml(title) + '</span>' : '') +
      '<span class="vote-total">共 ' + total + ' 人参与</span>' +
    '</div>' +
    '<div class="vote-options">' + rowsHtml + '</div>' +
  '</div>';
}
