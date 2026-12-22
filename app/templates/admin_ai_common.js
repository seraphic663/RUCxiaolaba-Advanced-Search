function aiCostText(cost) {
  if (!cost || !cost.available) return '金额待定（当前接口暂无价格表）';
  if (!cost.usage_complete && !cost.prompt_tokens && !cost.completion_tokens) return '费用未知（接口未返回用量）';
  return '¥' + cost.low_cny.toFixed(4) + '–' + cost.high_cny.toFixed(4) + (cost.usage_complete === false ? '（仅已返回用量）' : '');
}
function aiEstimateText(estimate) {
  return '预计 ' + aiCostText(estimate.cost) + ' · ' + estimate.seconds_low + '–' + estimate.seconds_high + ' 秒';
}
function aiMakeNode(tag, text, className) {
  var node = document.createElement(tag);
  if (text !== undefined) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}
function aiAppendHighlightedText(parent, fullText, quotes) {
  var text = String(fullText || '');
  if (!text) return;
  var ranges = [];
  (quotes || []).forEach(function(q) {
    var needle = String(q || '').trim();
    if (!needle) return;
    var idx = text.indexOf(needle);
    if (idx < 0) idx = text.toLowerCase().indexOf(needle.toLowerCase());
    if (idx >= 0) ranges.push([idx, idx + needle.length]);
  });
  if (!ranges.length) {
    parent.append(document.createTextNode(text));
    return;
  }
  ranges.sort(function(a, b) { return a[0] - b[0]; });
  var merged = [];
  ranges.forEach(function(r) {
    if (!merged.length || r[0] > merged[merged.length - 1][1]) {
      merged.push([r[0], r[1]]);
    } else if (r[1] > merged[merged.length - 1][1]) {
      merged[merged.length - 1][1] = r[1];
    }
  });
  var pos = 0;
  merged.forEach(function(r) {
    if (r[0] > pos) parent.append(document.createTextNode(text.slice(pos, r[0])));
    parent.append(aiMakeNode('mark', text.slice(r[0], r[1]), 'cited-quote'));
    pos = r[1];
  });
  if (pos < text.length) parent.append(document.createTextNode(text.slice(pos)));
}
function aiCompareCommentsAsc(a, b) {
  var ta = String(a.time || '');
  var tb = String(b.time || '');
  if (ta !== tb) {
    if (!ta) return 1;
    if (!tb) return -1;
    return ta < tb ? -1 : 1;
  }
  var ia = String(a.id || '');
  var ib = String(b.id || '');
  var na = Number(ia);
  var nb = Number(ib);
  if (ia && ib && !isNaN(na) && !isNaN(nb) && na !== nb) return na - nb;
  if (ia === ib) return 0;
  return ia < ib ? -1 : 1;
}
function buildAiCommentTree(rawComments) {
  var list = [];
  var seen = {};
  (rawComments || []).forEach(function(c) {
    if (!c) return;
    var cid = String(c.id || c.comment_id || '');
    var node = {
      id: cid,
      parent_id: String(c.parent_id || c.parent_comment_id || ''),
      time: String(c.time || c.create_time || ''),
      content: String(c.content || c.detail || c.text || ''),
      parent_content: String(c.parent_content || ''),
      children: [],
      hasParentInTree: false
    };
    if (cid) {
      if (seen[cid]) {
        if (!seen[cid].content && node.content) seen[cid].content = node.content;
        if (!seen[cid].parent_id && node.parent_id) seen[cid].parent_id = node.parent_id;
        if (!seen[cid].parent_content && node.parent_content) seen[cid].parent_content = node.parent_content;
        if (!seen[cid].time && node.time) seen[cid].time = node.time;
        return;
      }
      seen[cid] = node;
    }
    list.push(node);
  });
  list.sort(aiCompareCommentsAsc);
  var byId = {};
  list.forEach(function(node) {
    if (node.id) byId[node.id] = node;
  });
  var roots = [];
  list.forEach(function(node) {
    var parent = node.parent_id && node.parent_id !== node.id ? byId[node.parent_id] : null;
    if (parent) {
      node.hasParentInTree = true;
      parent.children.push(node);
    } else {
      roots.push(node);
    }
  });
  return roots;
}
function renderAiCommentTree(rawComments, postId, citedMap) {
  var roots = buildAiCommentTree(rawComments);
  var wrap = aiMakeNode('div', undefined, 'ai-comments-tree');
  var visited = {};
  function renderLevel(items, depth) {
    var frag = document.createDocumentFragment();
    items.forEach(function(comment, idx) {
      if (comment.id) {
        if (visited[comment.id]) return;
        visited[comment.id] = true;
      }
      var cmtId = 'c:' + postId + ':' + comment.id;
      var cmtQuotes = citedMap && citedMap[cmtId];
      var item = aiMakeNode('div', undefined, cmtQuotes ? 'ai-cmt is-cited' : 'ai-cmt');
      item.setAttribute('data-depth', String(depth));
      var indentPx = depth > 0 && depth <= 4 ? 12 : 0;
      item.style.setProperty('--indent', indentPx + 'px');
      var meta = aiMakeNode('div', undefined, 'ai-cmt-meta');
      if (depth === 0) {
        meta.append(aiMakeNode('b', '#' + (idx + 1), 'ai-cmt-num'));
      } else if (depth === 1) {
        meta.append(aiMakeNode('span', '回复', 'ai-depth-tag'));
      } else {
        meta.append(aiMakeNode('span', 'L' + (depth + 1) + (depth >= 4 ? '+' : ''), 'ai-depth-tag'));
      }
      var metaParts = [
        comment.time,
        comment.id ? '评论 #' + comment.id : '',
        (!comment.hasParentInTree && comment.parent_id) ? '回复评论 #' + comment.parent_id : ''
      ].filter(Boolean);
      if (metaParts.length) meta.append(document.createTextNode(metaParts.join(' · ')));
      if (cmtQuotes) meta.append(aiMakeNode('span', '已引用', 'cited-badge'));
      item.append(meta);
      var textEl = aiMakeNode('div', undefined, 'ai-cmt-text');
      aiAppendHighlightedText(textEl, comment.content, cmtQuotes);
      item.append(textEl);
      if (!comment.hasParentInTree && comment.parent_content) {
        item.append(aiMakeNode('div', '所回复的原评论：' + comment.parent_content, 'ai-cmt-parent'));
      }
      if (comment.children && comment.children.length) {
        var replies = aiMakeNode('div', undefined, 'ai-replies');
        replies.append(renderLevel(comment.children, depth + 1));
        item.append(replies);
      }
      frag.append(item);
    });
    return frag;
  }
  wrap.append(renderLevel(roots, 0));
  return wrap;
}
