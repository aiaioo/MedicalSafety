// The AI workspace (templates/ai.html): choose material, ask, follow the job, read the answer.
(function () {
  'use strict';
  var $ = function (id) { return document.getElementById(id); };
  var materials = { documents: [], reports: [] };
  var timer = null;

  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === 'text') node.textContent = attrs[k];
      else if (k.indexOf('on') === 0) node.addEventListener(k.slice(2), attrs[k]);
      else node.setAttribute(k, attrs[k]);
    });
    (children || []).forEach(function (c) {
      if (c) node.appendChild(typeof c === 'string' ? document.createTextNode(c) : c);
    });
    return node;
  }

  function call(url, options) {
    options = options || {};
    if (options.body) {
      options.body = JSON.stringify(options.body);
      options.headers = { 'Content-Type': 'application/json' };
    }
    return fetch(url, options).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        if (!r.ok) throw new Error(data.error || 'The server said ' + r.status);
        return data;
      });
    });
  }

  function problem(message) {
    $('problem').textContent = message || '';
    $('problem').hidden = !message;
  }

  // -- choosing ------------------------------------------------------------------------------------------------------

  function checkbox(cls, value, label) {
    var box = el('input', { type: 'checkbox', 'class': cls, value: value });
    return { box: box, label: el('label', {}, [box, ' ' + label]) };
  }

  function ocrButton(doc) {
    if (doc.role !== 'owner' || !materials.ocr_label) return null;
    var status = el('span', { 'class': 'ai-meta' });
    var url = '/api/doc/' + encodeURIComponent(doc.id) + '/ocr';
    function follow() {
      call(url).then(function (job) {
        status.textContent = job.message || '';
        if (job.state === 'running') setTimeout(follow, 3000);
        else if (job.state === 'done') button.remove();
        else button.disabled = false;
      }).catch(function (e) { status.textContent = e.message; });
    }
    var button = el('button', { type: 'button', 'class': 'btn', text: 'OCR…', onclick: function () {
      if (!window.confirm(materials.ocr_notice + '\n\nOCR "' + doc.title + '" now?')) return;
      button.disabled = true;
      call(url, { method: 'POST', body: {} }).then(follow).catch(function (e) {
        status.textContent = e.message;
        button.disabled = false;
      });
    } });
    return el('span', {}, [button, ' ', status]);
  }

  function showMaterials() {
    var docs = $('documents'), reports = $('reports');
    docs.textContent = reports.textContent = '';
    $('selectAll').checked = false;
    materials.documents.forEach(function (d) {
      var row = el('div', { 'class': 'ai-row' }, [checkbox('pick-doc', d.id, d.title).label]);
      var mark = el('span', { 'class': 'ai-meta' });
      function marked(kind) {
        mark.textContent = kind === 'image' ? 'scan, no text' : kind === 'mixed' ? 'some pages are scans' : '';
        if (kind === 'image' || kind === 'mixed') {
          var button = ocrButton(d);
          if (button) row.appendChild(button);
        }
      }
      row.appendChild(mark);
      if (d.kind) marked(d.kind);
      else call('/api/doc/' + encodeURIComponent(d.id) + '/text-kind').then(function (r) { marked(r.kind); }).catch(function () {});
      docs.appendChild(row);
    });
    materials.reports.forEach(function (r) {
      var whole = checkbox('pick-report', r.id, r.name);
      var list = el('div', { 'class': 'ai-sections' }, r.sections.map(function (s, i) {
        var one = checkbox('pick-section', String(i), s.title);
        one.box.dataset.report = r.id;
        one.box.addEventListener('change', function () {
          var all = list.querySelectorAll('input');
          var ticked = list.querySelectorAll('input:checked').length;
          whole.box.checked = ticked === all.length;
          whole.box.indeterminate = ticked > 0 && ticked < all.length;
        });
        return el('div', { 'class': 'ai-row', style: 'margin-left:' + Math.max(0, s.level - 1) * 14 + 'px' }, [one.label]);
      }));
      list.hidden = true;
      whole.box.addEventListener('change', function () {
        list.querySelectorAll('input').forEach(function (b) { b.checked = whole.box.checked; });
      });
      var toggle = r.sections.length ? el('button', { type: 'button', 'class': 'btn', text: 'Sections', onclick: function () {
        list.hidden = !list.hidden;
      } }) : null;
      reports.appendChild(el('div', {}, [el('div', { 'class': 'ai-row' }, [whole.label, toggle]), list]));
    });
    if (!materials.documents.length) docs.appendChild(el('p', { 'class': 'empty', text: 'No documents here.' }));
    if (!materials.reports.length) reports.appendChild(el('p', { 'class': 'empty', text: 'No reports here.' }));
  }

  function loadMaterials() {
    var scope = $('scope').value;
    if (!scope) return;
    call('/ai/api/materials?scope=' + encodeURIComponent(scope)).then(function (data) {
      if (scope !== $('scope').value) return;
      materials = data;
      showMaterials();
    }).catch(function (e) { problem(e.message); });
  }

  function chosen() {
    var documents = Array.prototype.map.call(document.querySelectorAll('.pick-doc:checked'), function (b) { return b.value; });
    var reports = [];
    document.querySelectorAll('.pick-report').forEach(function (box) {
      var sections = Array.prototype.filter.call(document.querySelectorAll('.pick-section:checked'), function (s) {
        return s.dataset.report === box.value;
      }).map(function (s) { return Number(s.value); });
      if (box.checked) reports.push({ id: box.value, sections: null });
      else if (sections.length) reports.push({ id: box.value, sections: sections });
    });
    return { documents: documents, reports: reports };
  }

  function ask() {
    var picked = chosen();
    problem('');
    $('ask').disabled = true;
    call('/ai/api/jobs', { method: 'POST', body: {
      scope: $('scope').value, question: $('question').value, model: $('model').value,
      documents: picked.documents, reports: picked.reports
    } }).then(function () {
      $('question').value = '';
      refresh();
    }).catch(function (e) { problem(e.message); }).then(function () { $('ask').disabled = false; });
  }

  // -- answers -------------------------------------------------------------------------------------------------------

  // Enough Markdown for an answer: headings, lists, bold and paragraphs, built as text nodes (never as HTML).
  function markdown(text) {
    var box = el('div', { 'class': 'ai-answer' });
    var list = null;
    function inline(node, line) {
      line.split(/\*\*(.+?)\*\*/).forEach(function (part, i) {
        node.appendChild(i % 2 ? el('strong', { text: part }) : document.createTextNode(part));
      });
      return node;
    }
    var table = null;
    text.split('\n').forEach(function (line) {
      if (/^\s*\|.*\|\s*$/.test(line)) {
        if (/^[\s|:-]+$/.test(line)) return;  // the rule under the header row
        var head = !table;
        if (head) table = box.appendChild(el('table'));
        var row = table.appendChild(el('tr'));
        line.trim().slice(1, -1).split('|').forEach(function (cell) {
          row.appendChild(inline(el(head ? 'th' : 'td'), cell.trim()));
        });
        list = null;
        return;
      }
      table = null;
      var heading = line.match(/^(#{1,6})\s+(.*)/);
      var item = line.match(/^\s*(?:[-*]|\d+\.)\s+(.*)/);
      if (item) {
        var tag = /^\s*\d/.test(line) ? 'OL' : 'UL';
        if (!list || list.tagName !== tag) list = box.appendChild(el(tag));
        list.appendChild(inline(el('li'), item[1]));
        return;
      }
      list = null;
      if (heading) box.appendChild(inline(el('h3'), heading[2]));
      else if (line.trim()) box.appendChild(inline(el('p'), line));
    });
    return box;
  }

  function citations(job) {
    return el('div', {}, job.answer.citations.map(function (c, i) {
      var link = '/annotations?doc=' + encodeURIComponent(c.doc_id) + '&type=pdf&page=' + c.page;
      var picture = el('img', { alt: 'The quoted part of page ' + c.page, loading: 'lazy', src: '/ai/api/job/' + job.id + '/snippet/' + i });
      return el('div', { 'class': 'ai-cite' }, [
        el('div', {}, ['[' + c.n + '] ', el('a', { href: link, target: '_blank', rel: 'noopener', text: c.title + ', page ' + c.page })]),
        el('div', { text: '“' + c.quote + '”' }),
        c.checked ? null : el('div', { 'class': 'ai-meta', text: 'From a scan: the quote could not be checked against text. Please verify it.' }),
        c.checked ? picture : el('details', {}, [el('summary', { text: 'Show the page' }), picture])
      ]);
    }));
  }

  var STATES = { queued: 'Waiting its turn', running: 'Working', waiting: 'Needs your reply', paused: 'Paused',
                 done: 'Answered', failed: 'Failed', stopped: 'Stopped' };

  function jobBox(job) {
    var state = STATES[job.state];
    if (job.state === 'paused' && job.resume_at) state = 'Paused until ' + new Date(job.resume_at).toLocaleString();
    var children = [
      el('h2', { text: job.question }),
      el('div', { 'class': 'ai-meta', text: state + ' · ' + job.pages_read + ' of ' + job.pages_total + ' selected pages read · ' +
                                             new Date(job.created_at).toLocaleString() })
    ];
    if (job.state !== 'done') {
      children.push(el('ul', { 'class': 'ai-events' }, job.events.map(function (e) { return el('li', { text: e.text }); })));
    }
    job.clarifications.forEach(function (c) {
      children.push(el('div', { 'class': 'ai-meta', text: 'Claude asked: ' + c.question.replace(/\*\*/g, '') + ' You replied: ' + c.answer }));
    });
    if (job.state === 'waiting' && job.asking) {
      var reply = el('textarea', { maxlength: '4000', 'aria-label': 'Your reply', 'data-job': job.id });
      children.push(el('div', { 'class': 'ai-ask' }, [markdown(job.asking.question), reply,
        el('button', { type: 'button', 'class': 'btn', text: 'Reply', onclick: function () {
          call('/ai/api/job/' + job.id + '/reply', { method: 'POST', body: { text: reply.value } })
            .then(refresh).catch(function (e) { problem(e.message); });
        } })]));
    }
    if (job.answer) {
      children.push(markdown(job.answer.text));
      if (job.answer.citations.length) children.push(citations(job));
    }
    var active = ['queued', 'running', 'waiting', 'paused'].indexOf(job.state) >= 0;
    children.push(el('button', { type: 'button', 'class': 'btn', text: active ? 'Stop' : 'Delete', onclick: function () {
      if (!active && !window.confirm('Delete this question and its answer?')) return;
      call('/ai/api/job/' + job.id + (active ? '/stop' : ''), { method: active ? 'POST' : 'DELETE' })
        .then(refresh).catch(function (e) { problem(e.message); });
    } }));
    return el('section', { 'class': 'ai-box' }, children);
  }

  // A box is rebuilt only when its job has changed, so that a reply being typed and pictures already shown stay.
  var shown = {};
  function showJobs(jobs) {
    var holder = $('jobs'), seen = {};
    jobs.forEach(function (job, i) {
      var key = JSON.stringify(job);
      var old = shown[job.id];
      if (!old || old.key !== key) {
        var box = jobBox(job);
        if (old) {
          var typed = old.box.querySelector('textarea'), fresh = box.querySelector('textarea');
          if (typed && fresh) fresh.value = typed.value;
          old.box.replaceWith(box);
        }
        shown[job.id] = { key: key, box: box };
      }
      seen[job.id] = true;
      if (holder.children[i] !== shown[job.id].box) holder.insertBefore(shown[job.id].box, holder.children[i] || null);
    });
    Object.keys(shown).forEach(function (id) {
      if (!seen[id]) { shown[id].box.remove(); delete shown[id]; }
    });
  }

  function refresh() {
    clearTimeout(timer);
    call('/ai/api/jobs').then(function (data) {
      showJobs(data.jobs);
      var busy = data.jobs.some(function (j) { return ['queued', 'running', 'paused'].indexOf(j.state) >= 0; });
      if (busy) timer = setTimeout(refresh, 3000);
    }).catch(function (e) { problem(e.message); });
  }

  $('selectAll').addEventListener('change', function () {
    var on = this.checked;
    document.querySelectorAll('.pick-doc, .pick-report, .pick-section').forEach(function (b) {
      b.checked = on;
      b.indeterminate = false;
    });
  });
  $('scope').addEventListener('change', loadMaterials);
  $('ask').addEventListener('click', ask);
  call('/ai/api/scopes').then(function (data) {
    data.scopes.forEach(function (s) { $('scope').appendChild(el('option', { value: s.value, text: s.label })); });
    if (data.scopes.some(function (s) { return s.value === data.default; })) $('scope').value = data.default;
    if (!data.runner) problem('The AI runner isn’t set up on this server, so questions can’t be asked yet.');
    loadMaterials();
  }).catch(function (e) { problem(e.message); });
  refresh();
})();
