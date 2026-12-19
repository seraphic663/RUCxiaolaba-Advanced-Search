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
      summary.textContent = active ? active.textContent.trim() : '全部';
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
      panel.classList.remove('align-right');
    }
    panel.hidden = !opening;
    if (opening && window.innerWidth > 600) {
      var rect = panel.getBoundingClientRect();
      if (rect.right > window.innerWidth - 12) {
        panel.classList.add('align-right');
      }
    }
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

  var clearBtn = document.getElementById('date-range-clear');
  if (clearBtn) {
    clearBtn.addEventListener('click', function() {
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
  }

  var closeBtn = document.getElementById('date-range-close');
  if (closeBtn) {
    closeBtn.addEventListener('click', function() {
      closePanel(true);
    });
  }

  root._clearDateFilter = function() {
    root.dataset.from = '';
    root.dataset.to = '';
    root.dataset.preset = '';
    fromInput.value = '';
    toInput.value = '';
    error.textContent = '';
    updateView();
    closePanel(false);
    if (typeof onChange === 'function') onChange();
  };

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

// ===== Local Search History (no login required) =====
var SEARCH_HISTORY_KEY = 'rucxlb-search-history';
var SEARCH_HISTORY_MAX = 12;

function loadSearchHistory() {
  try {
    var list = JSON.parse(localStorage.getItem(SEARCH_HISTORY_KEY) || '[]');
    return Array.isArray(list) ? list.filter(function(x) { return typeof x === 'string' && x.trim(); }) : [];
  } catch (e) {
    return [];
  }
}

function saveSearchHistory(list) {
  try {
    localStorage.setItem(SEARCH_HISTORY_KEY, JSON.stringify(list.slice(0, SEARCH_HISTORY_MAX)));
  } catch (e) {}
}

function recordSearchHistory(query) {
  var q = String(query || '').trim();
  if (!q || q.length > 100) return;
  var list = loadSearchHistory().filter(function(item) { return item !== q; });
  list.unshift(q);
  saveSearchHistory(list);
}

function setupSearchHistory(inputEl, popoverEl, onSelect) {
  if (!inputEl || !popoverEl) return;

  function render() {
    var list = loadSearchHistory();
    if (!list.length) {
      popoverEl.hidden = true;
      popoverEl.innerHTML = '';
      return;
    }
    var chips = list.map(function(q, idx) {
      return '<span class="search-history-chip" data-idx="' + idx + '">' +
        '<span class="chip-text">' + escapeHtml(q) + '</span>' +
        '<button type="button" class="chip-del" data-del="' + idx + '" aria-label="删除">×</button>' +
      '</span>';
    }).join('');
    popoverEl.innerHTML =
      '<div class="search-history-head"><span>最近搜索</span><button type="button" class="search-history-clear">清空</button></div>' +
      '<div class="search-history-list">' + chips + '</div>';
    popoverEl.hidden = false;
  }

  function hide() {
    popoverEl.hidden = true;
  }

  inputEl.addEventListener('focus', function() {
    if (!inputEl.value.trim()) render();
  });
  inputEl.addEventListener('input', function() {
    if (!inputEl.value.trim()) render();
    else hide();
  });
  popoverEl.addEventListener('mousedown', function(e) {
    e.preventDefault();
  });
  popoverEl.addEventListener('click', function(e) {
    var clearBtn = e.target.closest('.search-history-clear');
    if (clearBtn) {
      saveSearchHistory([]);
      hide();
      return;
    }
    var delBtn = e.target.closest('.chip-del');
    if (delBtn) {
      var idx = Number(delBtn.getAttribute('data-del'));
      var list = loadSearchHistory();
      list.splice(idx, 1);
      saveSearchHistory(list);
      render();
      return;
    }
    var chip = e.target.closest('.search-history-chip');
    if (chip) {
      var idx2 = Number(chip.getAttribute('data-idx'));
      var q = loadSearchHistory()[idx2];
      if (q) {
        inputEl.value = q;
        hide();
        if (typeof onSelect === 'function') onSelect(q);
      }
    }
  });
  document.addEventListener('click', function(e) {
    if (!popoverEl.hidden && e.target !== inputEl && !popoverEl.contains(e.target)) hide();
  });
  document.addEventListener('keydown', function(e) {
    if (e.key === 'Escape' && !popoverEl.hidden) hide();
  });
}

// ===== Local Bookmarks (no login required) =====
var BOOKMARKS_KEY = 'rucxlb-bookmarks';
var BOOKMARKS_MAX = 100;

function loadBookmarks() {
  try {
    var list = JSON.parse(localStorage.getItem(BOOKMARKS_KEY) || '[]');
    return Array.isArray(list) ? list.filter(function(x) { return x && x.id; }) : [];
  } catch (e) {
    return [];
  }
}

function saveBookmarks(list) {
  try {
    localStorage.setItem(BOOKMARKS_KEY, JSON.stringify(list.slice(0, BOOKMARKS_MAX)));
  } catch (e) {}
}

function isPostBookmarked(postId) {
  var pid = String(postId || '');
  return loadBookmarks().some(function(item) { return String(item.id) === pid; });
}

function updateBookmarkBadge() {
  var count = loadBookmarks().length;
  var badge = document.getElementById('bookmark-badge');
  var toggle = document.getElementById('bookmark-toggle');
  if (badge) badge.textContent = count > 0 ? String(count) : '';
  if (toggle) toggle.classList.toggle('has-items', count > 0);
}

function togglePostBookmark(post, btnEl) {
  if (!post || !post.id) return false;
  var pid = String(post.id);
  var list = loadBookmarks();
  var idx = list.findIndex(function(item) { return String(item.id) === pid; });
  var saved;
  if (idx >= 0) {
    list.splice(idx, 1);
    saved = false;
  } else {
    list.unshift({
      id: pid,
      content: String(post.content || '').slice(0, 180),
      category: String(post.category || ''),
      time: String(post.time || ''),
      savedAt: Date.now()
    });
    saved = true;
  }
  saveBookmarks(list);
  updateBookmarkBadge();
  if (btnEl) {
    btnEl.classList.toggle('saved', saved);
    btnEl.textContent = saved ? '★' : '☆';
    btnEl.title = saved ? '取消收藏' : '收藏帖子';
  }
  return saved;
}

function renderBookmarksModal(onOpenPost) {
  var listEl = document.getElementById('bookmarks-list');
  if (!listEl) return;
  var list = loadBookmarks();
  if (!list.length) {
    listEl.innerHTML = '<div style="color:var(--ui-muted);text-align:center;padding:24px 8px;font-size:13px;">还没有收藏的帖子，点击帖子右上角 ☆ 即可收藏（仅保存在本机浏览器）</div>';
    return;
  }
  listEl.innerHTML = list.map(function(item) {
    var meta = (item.category ? '[' + escapeHtml(item.category) + '] ' : '') +
      '#' + escapeHtml(item.id) + (item.time ? ' · ' + escapeHtml(item.time) : '');
    return '<div class="bookmark-item" data-pid="' + escapeHtml(item.id) + '">' +
      '<div class="bookmark-item-meta"><span>' + meta + '</span>' +
      '<button type="button" class="bookmark-item-del" data-del-pid="' + escapeHtml(item.id) + '">移除</button></div>' +
      '<div class="bookmark-item-text" data-open-pid="' + escapeHtml(item.id) + '">' + escapeHtml(item.content || '(无正文)') + '</div>' +
    '</div>';
  }).join('');
  listEl.onclick = function(e) {
    var del = e.target.closest('[data-del-pid]');
    if (del) {
      var pid = del.getAttribute('data-del-pid');
      saveBookmarks(loadBookmarks().filter(function(x) { return String(x.id) !== pid; }));
      updateBookmarkBadge();
      renderBookmarksModal(onOpenPost);
      document.querySelectorAll('.bookmark-btn[data-pid="' + pid + '"]').forEach(function(b) {
        b.classList.remove('saved');
        b.textContent = '☆';
      });
      return;
    }
    var open = e.target.closest('[data-open-pid]');
    if (open && typeof onOpenPost === 'function') {
      closeBookmarks();
      onOpenPost(open.getAttribute('data-open-pid'));
    }
  };
}

function openBookmarks(onOpenPost) {
  renderBookmarksModal(onOpenPost);
  var backdrop = document.getElementById('bookmarks-backdrop');
  if (backdrop) backdrop.classList.add('open');
}

function closeBookmarks() {
  var backdrop = document.getElementById('bookmarks-backdrop');
  if (backdrop) backdrop.classList.remove('open');
}

function clearAllBookmarks(onOpenPost) {
  saveBookmarks([]);
  updateBookmarkBadge();
  renderBookmarksModal(onOpenPost);
  document.querySelectorAll('.bookmark-btn.saved').forEach(function(b) {
    b.classList.remove('saved');
    b.textContent = '☆';
  });
}
