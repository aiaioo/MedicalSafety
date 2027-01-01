// The AI workspace (templates/ai.html): choose material, ask, follow the job, read the answer.
(function () {
  'use strict';
  var $ = function (id) { return document.getElementById(id); };
  var materials = { documents: [], reports: [] };
  var timer = null;
  var pollProblem = '';  // what the last failed look at the jobs put up, to be taken down once one succeeds
  var held = {};  // {job id: the job as last sent}: the server says "same" rather than send one of these again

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
    // `unsure`: the server may have had the request all the same
    var lost = function (message) { var e = new Error(message); e.unsure = true; throw e; };
    return fetch(url, options).catch(function () {
      lost('The server could not be reached: check your internet connection.');
    }).then(function (r) {
      return r.text().catch(function () {  // the answer was cut off part way, as when the computer sleeps
        lost('The connection to the server was lost.');
      }).then(function (text) {
        var data = null;
        try { data = JSON.parse(text); } catch (e) { /* not JSON */ }
        if (!r.ok) throw new Error(data && data.error || 'The server said ' + r.status);
        if (data === null) {  // a page instead of an answer: the request was sent on to the lock or sign-in page
          throw new Error(r.url.indexOf('/encryption-key') >= 0
            ? 'The site has restarted and is locked until an administrator enters the encryption key at /encryption-key. Then reload this page.'
            : 'The server sent a page instead of an answer. Reload this page: you may need to sign in again.');
        }
        return data;
      });
    });
  }

  function problem(message) {
    $('problem').textContent = message || '';
    $('problem').hidden = !message;
  }

  // What stops a question being sent is said beside the buttons that send it.
  function askProblem(message) {
    $('askProblem').textContent = message || '';
    $('askProblem').hidden = !message;
  }

  // -- not losing what was typed -------------------------------------------------------------------------------------

  // Each box's text is kept in this tab (sessionStorage: it outlasts a reload or signing in again, not the tab) until
  // the server has taken it. `key` says which box: 'question:<cause>', 'more:<job>', 'note:<job>' or 'reply:<job>'.
  var failures = {};  // {key: why its last send failed}, as a job's box is built again whenever the job changes

  function draft(key) {
    try { return sessionStorage.getItem('ai-draft:' + key) || ''; } catch (e) { return ''; }
  }

  function keep(key, text) {
    try {
      if (text) sessionStorage.setItem('ai-draft:' + key, text);
      else sessionStorage.removeItem('ai-draft:' + key);
    } catch (e) { /* no room, or storage is off: the text is still in the box */ }
  }

  function unsent(error) {
    return error.message.replace(/\.?$/, '.') + ' What you typed has been kept.' +
      (error.unsure ? ' Before sending it again, check that it is not already listed below.' : '');
  }

  // How much each box takes, as the server does (ai_web.MAX_QUESTION_CHARS and MAX_REPLY_CHARS). The boxes have no
  // maxlength, which would cut a paste short without a word: all of it stays, with a warning, and is not sent.
  var QUESTION_CHARS = 8000, REPLY_CHARS = 4000;

  function over(area, most) {
    return area.value.trim().length - most;
  }

  function overWarning(area, most) {
    var said = el('p', { 'class': 'ai-error', role: 'alert', 'data-over': '' });
    var tell = function () {
      var extra = over(area, most);
      said.textContent = extra > 0 ? 'Too long to send: ' + extra.toLocaleString() + (extra === 1 ? ' character' : ' characters') + ' over the limit of ' +
        most.toLocaleString() + '. Shorten the text; none of it has been cut.' : '';
      said.hidden = extra <= 0;
    };
    area.addEventListener('input', tell);
    tell();
    return { said: said, tell: tell };
  }

  // A job's box to type in, with the place just above its button where a failure to send is said.
  function writing(key, area) {
    area.value = draft(key);
    area.setAttribute('data-draft', key);
    area.addEventListener('input', function () { keep(key, area.value); });
    var said = el('p', { 'class': 'ai-error', role: 'alert', 'data-failure': key, text: failures[key] || '' });
    said.hidden = !failures[key];
    return said;
  }

  function fail(key, message) {
    failures[key] = message;
    document.querySelectorAll('[data-failure="' + key + '"]').forEach(function (p) {
      p.textContent = message;
      p.hidden = !message;
    });
  }

  // Sends what is in the box: it is emptied, and its copy dropped, only once the server has taken it.
  function submit(key, area, button, url, body) {
    var sent = area.value;
    keep(key, sent);
    fail(key, '');
    button.disabled = true;
    return call(url, { method: 'POST', body: body }).then(function (made) {
      if (draft(key) === sent) keep(key, '');
      var boxes = Array.prototype.slice.call(document.querySelectorAll('[data-draft="' + key + '"]'));
      if (boxes.indexOf(area) < 0) boxes.push(area);
      boxes.forEach(function (a) {
        if (a.value !== sent) return;
        a.value = '';
        a.dispatchEvent(new Event('input'));  // for what watches the box
      });
      return made;
    }).catch(function (e) {
      fail(key, unsent(e));
      throw e;
    }).finally(function () { button.disabled = false; });
  }

  // -- choosing ------------------------------------------------------------------------------------------------------

  function checkbox(cls, value, label) {
    var box = el('input', { type: 'checkbox', 'class': cls, value: value });
    return { box: box, label: el('label', {}, [box, ' ' + label]) };
  }

  function countChosen() {
    askProblem('');  // the selection changed, so an earlier complaint about it no longer holds
    var picked = chosen();
    var sections = picked.reports.length;
    $('chosen').textContent = !picked.documents.length && !sections
      ? 'Nothing selected: Claude chooses what is relevant from all of this cause’s documents and reports'
      : picked.documents.length + (picked.documents.length === 1 ? ' document, ' : ' documents, ') +
        sections + (sections === 1 ? ' report' : ' reports') + ' selected';
    ['documents', 'reports'].forEach(function (kind) {
      var all = shownBoxes(kind);
      var ticked = all.filter(function (b) { return b.checked; }).length;
      $(kind + 'All').checked = all.length > 0 && ticked === all.length;
      $(kind + 'All').indeterminate = ticked > 0 && ticked < all.length;
    });
  }

  // The boxes of the documents or reports the search has not hidden: what that list's "Select all" ticks.
  function shownBoxes(kind) {
    return Array.prototype.filter.call($(kind).querySelectorAll('input[type=checkbox]'), function (b) {
      return !b.closest('.ai-items > [hidden]');
    });
  }

  // Whether a word of the name (after a space, "_", "-", a bracket and so on) begins with what was typed.
  function startsAWord(name, typed) {
    for (var i = name.indexOf(typed); i >= 0; i = name.indexOf(typed, i + 1)) {
      if (i === 0 || !/[\p{L}\p{M}\p{N}]/u.test(name[i - 1])) return true;
    }
    return false;
  }

  // Shows the documents or reports in whose name every word typed begins a word. What is hidden stays selected.
  function search(kind) {
    var words = $(kind + 'Search').value.toLowerCase().split(/\s+/).filter(Boolean);
    var list = $(kind), found = 0, rows = list.querySelectorAll(':scope > div:not(.none-found)');
    rows.forEach(function (row) {
      var name = row.querySelector('label').textContent.trim().toLowerCase();
      row.hidden = !words.every(function (w) { return startsAWord(name, w); });
      if (!row.hidden) found++;
    });
    var none = list.querySelector('.none-found');
    if (none) none.remove();
    if (rows.length && !found) list.appendChild(el('div', { 'class': 'none-found' }, [el('p', { 'class': 'empty', text: 'No ' + kind + ' match.' })]));
  }

  function showMaterials() {
    var docs = $('documents'), reports = $('reports');
    docs.textContent = reports.textContent = '';
    materials.documents.forEach(function (d) {
      var row = el('div', { 'class': 'ai-item' }, [checkbox('pick-doc', d.id, d.title).label]);
      function marked(kind) {
        var label = { image: 'images', text: 'text', mixed: 'text and images' }[kind];
        if (label) row.appendChild(el('span', { 'class': 'ai-pill', text: label }));
      }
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
        return el('div', { 'class': 'ai-item', style: 'margin-left:' + Math.max(0, s.level - 1) * 14 + 'px' }, [one.label]);
      }));
      list.hidden = true;
      whole.box.addEventListener('change', function () {
        list.querySelectorAll('input').forEach(function (b) { b.checked = whole.box.checked; });
      });
      var toggle = r.sections.length ? el('button', { type: 'button', 'class': 'ai-link', text: 'Sections', 'aria-expanded': 'false',
        onclick: function () {
          list.hidden = !list.hidden;
          toggle.setAttribute('aria-expanded', String(!list.hidden));
        } }) : null;
      reports.appendChild(el('div', {}, [el('div', { 'class': 'ai-item' }, [whole.label, toggle]), list]));
    });
    if (!materials.documents.length) docs.appendChild(el('p', { 'class': 'empty', text: 'No documents in this cause.' }));
    if (!materials.reports.length) reports.appendChild(el('p', { 'class': 'empty', text: 'No reports in this cause.' }));
    search('documents');
    search('reports');
    countChosen();
  }

  // What Claude remembers of the chosen cause, so that it can be read and put right.
  // Fetched only when the panel is opened, never with the progress of a question: checking what may be shown is work.
  var memoryOf = null, memoryAgain = false;  // the cause being fetched, and whether it was asked for again meanwhile

  function loadMemory() {
    var cause = $('cause').value;
    if (!cause) return;
    if (memoryOf === cause) { memoryAgain = true; return; }  // one at a time: they would pile up
    memoryOf = cause;
    memoryAgain = false;
    call('/ai/api/memory?cause=' + encodeURIComponent(cause)).then(function (data) {
      if (cause !== $('cause').value) return;
      $('memoryTitle').textContent = 'Claude’s memory of this cause (' + data.entries.length + ')';
      $('memoryList').textContent = data.entries.length ? '' : 'Nothing remembered yet.';
      data.entries.forEach(function (e) {
        $('memoryList').appendChild(el('div', { 'class': 'ai-memory' }, [
          el('div', {}, [el('div', { text: e.text }),
                         el('div', { 'class': 'ai-muted', text: e.agent + ', ' + new Date(e.at).toLocaleDateString() })]),
          el('button', { type: 'button', 'class': 'ai-link', text: 'Forget', onclick: function () {
            call('/ai/api/memory/' + e.id + '?cause=' + encodeURIComponent(cause), { method: 'DELETE' })
              .then(loadMemory).catch(function (error) { problem(error.message); });
          } })]));
      });
    }).catch(function (e) { problem(e.message); })
      .then(function () {
        if (memoryOf !== cause) return;
        memoryOf = null;
        if (memoryAgain) loadMemory();
      });
  }

  function loadMaterials() {
    var cause = $('cause').value;
    if (!cause) return;
    $('memory').hidden = false;
    $('memory').open = false;
    $('memoryTitle').textContent = 'Claude’s memory of this cause';
    $('memoryList').textContent = 'Loading…';
    materials = { documents: [], reports: [] };
    showMaterials();
    call('/ai/api/materials?cause=' + encodeURIComponent(cause)).then(function (data) {
      if (cause !== $('cause').value) return;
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

  // Sending scans to the OCR service is the user's call: resolves to the ids to OCR, or null to ask nothing.
  function agreeToOcr(cause, documents) {
    if (!documents.length) return Promise.resolve([]);
    return call('/ai/api/ocr-check', { method: 'POST', body: { cause: cause, documents: documents } }).then(function (need) {
      if (!need.documents.length) return [];
      $('ocrList').textContent = '';
      need.documents.forEach(function (d) {
        $('ocrList').appendChild(el('li', { text: d.title + ' (' + d.pages + (d.pages === 1 ? ' page)' : ' pages)') }));
      });
      $('ocrNotice').textContent = need.notice;
      var dialog = $('ocrDialog');
      dialog.returnValue = '';  // closing with Escape leaves it empty
      dialog.showModal();
      return new Promise(function (resolve) {
        dialog.addEventListener('close', function () {
          resolve(dialog.returnValue === 'ocr' ? need.documents.map(function (d) { return d.id; }) : null);
        }, { once: true });
      });
    });
  }

  // How much of the allowance is used, for the warning before anything long is started.
  function usageWarning(usage, ceiling) {
    var used = usage && Object.keys(usage.windows).map(function (k) {
      return (k === 'five_hour' ? '5-hour limit ' : 'weekly limit ') + Math.round(100 * usage.windows[k].used) + '% used';
    }).join(', ');
    return (used ? 'At the last reading: ' + used + '. ' : '') + 'It pauses at ' + Math.round(100 * ceiling) +
      '% and carries on when the limit resets.';
  }

  function confirmThink(kind, rounds) {
    $('thinkWho').textContent = (kind === 'review'
      ? 'A Critic will look for flaws and a Perfectionist will put them right, for '
      : 'A Proponent and a Critic will argue this out for ') + rounds + ', partly on Opus.';
    $('thinkUsage').textContent = usageWarning(lastUsage.usage, lastUsage.ceiling);
    $('thinkStart').disabled = !!analysing;
    $('thinkBusy').hidden = !analysing;
    var dialog = $('thinkDialog');
    dialog.returnValue = '';  // closing with Escape leaves it empty
    dialog.showModal();
    return new Promise(function (resolve) {
      dialog.addEventListener('close', function () { resolve(dialog.returnValue === 'start'); }, { once: true });
    });
  }

  // A full analysis is long and costly: say what it involves before it starts.
  function confirmFull(cause, documents, all) {
    return call('/ai/api/full-check', { method: 'POST', body: { cause: cause, documents: documents, all: all } }).then(function (need) {
      $('fullSize').textContent = need.pages + (all ? ' pages: nothing is selected, so every document in the cause is read' : ' pages selected') + (need.scans ? ', ' + need.scans + ' of them images' : '') + '.';
      $('fullUsage').textContent = usageWarning(need.usage, need.ceiling);
      var dialog = $('fullDialog');
      dialog.returnValue = '';
      dialog.showModal();
      return new Promise(function (resolve) {
        dialog.addEventListener('close', function () {
          resolve(dialog.returnValue === 'start' ? { merged: $('fullMerged').checked, documents: need.documents } : null);
        }, { once: true });
      });
    });
  }

  function fullAnalysis() {
    var picked = chosen(), cause = $('cause').value;
    var none = !picked.documents.length && !picked.reports.length;
    askProblem('');
    keep('question:' + cause, $('question').value);
    starting = true;
    showRunning();
    confirmFull(cause, picked.documents, none).then(function (limits) {
      if (limits === null) return;
      return agreeToOcr(cause, limits.documents).then(function (ocr) {
        if (ocr === null) return;
        return call('/ai/api/jobs', { method: 'POST', body: {
          full: true, sessions: limits.sessions, merged: limits.merged, cause: cause, question: $('question').value,
          documents: picked.documents, reports: picked.reports, ocr: ocr
        } }).then(function (made) {
          $('question').value = '';
          keep('question:' + cause, '');
          showButtons();
          goTo = made.id;
          refresh();
        });
      });
    }).catch(function (e) { askProblem(unsent(e)); }).then(function () { starting = false; showRunning(); });
  }

  function ask() {
    var picked = chosen(), cause = $('cause').value, question = $('question').value;
    askProblem('');
    if (!question.trim()) return askProblem('Write a question.');
    keep('question:' + cause, question);
    asking = true;
    showButtons();
    agreeToOcr(cause, picked.documents).then(function (ocr) {
      if (ocr === null) return;
      return call('/ai/api/jobs', { method: 'POST', body: {
        cause: cause, question: question, model: $('model').value,
        documents: picked.documents, reports: picked.reports, ocr: ocr
      } }).then(function (made) {
        $('question').value = '';
        keep('question:' + cause, '');
        goTo = made.id;
        refresh();
      });
    }).catch(function (e) { askProblem(unsent(e)); }).then(function () { asking = false; showButtons(); });
  }

  // -- answers -------------------------------------------------------------------------------------------------------

  // Enough Markdown for an answer: headings, lists, bold and paragraphs, built as text nodes (never as HTML).
  // Links are made only to the literature sites.
  var SITE = 'https://(?:(?:[a-z0-9-]+\\.)*(?:gov\\.in|nic\\.in|ncbi\\.nlm\\.nih\\.gov|who\\.int|nice\\.org\\.uk)|doi\\.org|' +
    '(?:www\\.)?(?:indiankanoon\\.org|livelaw\\.in|barandbench\\.com|casemine\\.com|latestlaws\\.com|scconline\\.com|medicaldialogues\\.in|taxguru\\.in))/[^\\s)\\]>]*[^\\s)\\]>.,;:]';
  var LINK = new RegExp('(\\[[^\\]]+\\]\\(' + SITE + '\\)|' + SITE + ')');
  function linked(into, text) {
    text.split(LINK).forEach(function (part, i) {
      if (!part) return;
      if (!(i % 2)) return into.appendChild(document.createTextNode(part));
      var named = part.match(/^\[([^\]]+)\]\((.*)\)$/);
      into.appendChild(el('a', { href: named ? named[2] : part, target: '_blank', rel: 'noopener noreferrer',
                                 text: named ? named[1] : part }));
    });
  }

  function markdown(text, onRef) {
    var box = el('div', { 'class': 'ai-answer' });
    var list = null;
    function inline(node, line) {
      line.split(/\*\*(.+?)\*\*/).forEach(function (part, i) {
        var into = i % 2 ? node.appendChild(el('strong')) : node;
        part.split(/\[(\d+)\]/).forEach(function (piece, j) {
          if (j % 2 && onRef) {
            into.appendChild(el('button', { type: 'button', 'class': 'ai-ref', text: piece, 'aria-label': 'Source ' + piece,
                                            onclick: function () { onRef(Number(piece)); } }));
          } else {
            if (j % 2) into.appendChild(document.createTextNode('[' + piece + ']'));
            else linked(into, piece);
          }
        });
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

  // The sources under an answer (or a finding), closed until asked for; returns {node, show(n)}.
  function citations(job, finding) {
    var cards = {};
    var list = (finding || job.answer).citations.map(function (c, i) {
      var link = '/annotations?doc=' + encodeURIComponent(c.doc_id) + '&type=pdf&page=' + c.page;
      var picture = el('img', { alt: 'The quoted part of page ' + c.page, loading: 'lazy', src: '/ai/api/job/' + job.id + '/snippet/' + i + (finding ? '?finding=' + finding.id : '') });
      var card = el('div', { 'class': 'ai-cite' }, [
        el('div', {}, [finding ? null : '[' + c.n + '] ', el('a', { href: link, target: '_blank', rel: 'noopener', text: c.title + ', page ' + c.page })]),
        el('blockquote', { text: '“' + c.quote + '”' }),
        c.checked ? null : el('div', { 'class': 'ai-muted', text: 'From a scan: the quote could not be checked against text. Please verify it.' }),
        c.checked ? picture : el('details', {}, [el('summary', { text: 'Show the page' }), picture])
      ]);
      cards[c.n] = card;
      return card;
    });
    var node = el('details', { 'class': 'ai-sources', 'data-k': 'sources' + (finding ? finding.id : '') },
                  [el('summary', { text: 'Sources (' + list.length + ')' })].concat(list));
    return { node: node, show: function (n) {
      var card = cards[n];
      if (!card) return;
      node.open = true;
      card.scrollIntoView({ block: 'center', behavior: 'smooth' });
      card.classList.add('flash');
      setTimeout(function () { card.classList.remove('flash'); }, 1500);
    } };
  }

  var STATUS = { proved: 'Proved on the records', arguable: 'Arguable', not_borne_out: 'Not borne out',
                 cannot_be_tested: 'Cannot be tested' };

  var DOING = { read: 'the Worker is reading', question: 'the Questioner is asking', answer: 'the Worker is answering',
                check: 'the Checker is testing the findings', report: 'the Reporter is writing' };

  // In place of the link to a report that has gone.
  function deletedReport(r) {
    return el('span', {}, [el('s', { text: r.name }), ' \u2014 this report was deleted by the user']);
  }

  // The reports of a finished (or writing) analysis, in the order made; each name says its class.
  function reportList(reports) {
    var box = el('div', { 'class': 'ai-reports' });
    reports.forEach(function (r) {
      if (r.deleted) {
        box.appendChild(el('div', { 'class': 'ai-report ai-muted' }, [deletedReport(r)]));
        return;
      }
      var pdf = '/api/report/' + r.id + '/export';
      box.appendChild(el('div', { 'class': 'ai-report' }, [
        el('a', { href: '/reports?report=' + r.id, target: '_blank', text: r.name }),
        el('span', { 'class': 'ai-muted' }, [el('a', { href: pdf, text: 'PDF', 'data-progress': '',
                                                      title: 'Without the source pages; the report’s own page offers them' })])]));
    });
    return box;
  }

  // What a finished (or stopped) analysis came to.
  function runSummary(r) {
    function count(n, one) { return n + ' ' + one + (n === 1 ? '' : 's'); }
    return el('div', { 'class': 'ai-exchange' }, [
      el('strong', { text: 'The run' }),
      el('div', { text: 'Took ' + r.took + (r.working ? ', of which Claude was working ' + r.working : '') + '. ' +
                        count(r.sessions, 'session') + ', ' + count(r.round, 'round') + ' of questions and checks.' }),
      el('div', { text: 'Coverage: ' + r.pages_done + ' of ' + count(r.pages_total, 'page') + ' recorded' +
                        (r.not_relevant ? ' (' + r.not_relevant + ' not relevant)' : '') + ', in ' + count(r.documents, 'document') +
                        (r.sections_total ? '; ' + r.sections_done + ' of ' + count(r.sections_total, 'report section') + ' read' : '') + '.' }),
      el('div', { text: count(r.findings, 'finding') + ' (' + r.upheld + ' upheld, ' + r.disputed + ' disputed, ' +
                        r.unchecked + ' unchecked), ' + count(r.questions, 'question') + ', ' + count(r.reports, 'report') + '.' })]);
  }

  // A full analysis: the ledger of findings, the rounds and what has been read.
  function analysis(job) {
    var f = job.full, checker = f.merged ? 'Reviewer' : 'Checker';
    var counts = Object.keys(STATUS).map(function (s) {
      var n = f.findings.filter(function (x) { return x.status === s; }).length;
      return n ? n + ' ' + STATUS[s].toLowerCase() : null;
    }).filter(Boolean).join(' · ');
    var findings = el('details', { 'class': 'ai-part', 'data-k': 'findings' }, [
      el('summary', { text: 'Findings (' + f.findings.length + ')' + (counts ? ': ' + counts : '') })
    ].concat(f.findings.map(function (x) {
      return el('div', { 'class': 'ai-finding', 'data-finding': x.id }, [
        el('div', {}, [el('strong', { text: x.id + ' ' + x.claim })]),
        el('div', { 'class': 'ai-muted', text: STATUS[x.status] + ' · ' + (x.check === 'upheld' ? 'Upheld by the ' + checker
          : x.check === 'challenged' ? 'Disputed by the ' + checker : 'Not yet checked') }),
        x.detail ? el('div', { text: x.detail }) : null,
        x.check === 'challenged' ? el('div', { 'class': 'ai-exchange', text: checker + ': ' + x.checks[x.checks.length - 1].reason }) : null,
        x.citations.length ? citations(job, x).node : null]);
    })));
    var coverage = el('details', { 'class': 'ai-part', 'data-k': 'coverage' }, [el('summary', { text: 'Coverage' })].concat(
      f.coverage.map(function (c) {
        return el('div', { text: c.title + ': ' + c.done + ' of ' + c.total + ' pages' +
                                 (c.not_relevant ? ' (' + c.not_relevant + ' not relevant)' : '') });
      })));
    var rounds = [];
    for (var n = 1; n <= f.round; n++) {
      rounds.push(el('div', { 'class': 'ai-finding' }, [el('strong', { text: 'Round ' + n })].concat(
        f.questions.filter(function (q) { return q.round === n; }).map(function (q) {
          return el('div', { 'class': 'ai-exchange' }, [el('div', { text: q.id + ' ' + q.question }),
                                                       el('div', { 'class': 'ai-muted', text: q.answer || 'Not yet answered' })]);
        }),
        [].concat.apply([], f.findings.map(function (x) {
          return x.checks.filter(function (c) { return c.round === n; }).map(function (c) {
            return el('div', { text: x.id + ' ' + c.verdict + ': ' + c.reason });
          });
        })))));
    }
    var talk = f.round ? el('details', { 'class': 'ai-part', 'data-k': 'rounds' },
                           [el('summary', { text: 'Rounds: questions, answers and checks' })].concat(rounds)) : null;
    var book = f.notebook.length ? el('details', { 'class': 'ai-part', 'data-k': 'notebook' }, [
      el('summary', { text: 'Working notebook (' + f.notebook.filter(function (n) { return !n.done; }).length + ' open)' })
    ].concat(f.notebook.map(function (n) {
      return el('div', { 'class': 'ai-finding' + (n.done ? ' ai-muted' : '') }, [
        el('div', { text: n.text }), el('div', { 'class': 'ai-muted', text: n.id + ' · ' + n.agent + (n.done ? ' · done' : '') })]);
    }))) : null;
    var t = f.tokens;
    var used = t ? el('div', { 'class': 'ai-part ai-muted', text: 'Tokens so far: ' + [['read for the first time', t['new'] + t.written],
      ['re-read from cache', t.cached], ['written by Claude', t.output]].map(function (p) {
        return Math.round(p[1] / 1000) + 'k ' + p[0]; }).join(', ') }) : null;
    var size = f.context ? el('div', { 'class': 'ai-part ai-muted', text: 'Context: ' + Math.round(f.context.now / 1000) +
      'k tokens, ' + Math.round(100 * f.context.now / f.context.window) + '% of the window' }) : null;
    return [f.run ? runSummary(f.run) : null, f.reports.length ? reportList(f.reports) : null, findings, talk, book,
            coverage, used, size].filter(Boolean);
  }

  function when(iso) {
    var d = new Date(iso);
    return (d.toDateString() === new Date().toDateString() ? '' : d.toLocaleDateString([], { weekday: 'short', day: 'numeric',
      month: 'short' }) + ', ') + d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  }

  function limitReached(name) {
    var which = { five_hour: 'The 5-hour Claude usage limit', seven_day: 'The weekly Claude usage limit' }[name];
    return (which || 'A Claude usage limit') + ' has been reached, or nearly.';
  }

  // Prompts for common tasks, put in the question box to be read and changed before asking. "Black out" must stay in
  // the blacking-out one: it is what lets Claude do it (see wants_redaction in ai_jobs.py).
  function crossExamination(asker, whose) {
    return 'Create a list of questions that the ' + asker + ' might ask in cross-examination to disprove the assertions in ' +
      whose + '. Choose questions whose answers are in the medical records or reference documents and would weaken the ' +
      'assertions, and point to the relevant pages. For each question, explain how the other side can show the statement ' +
      'to be false if the witness persists in it, and what happens to the assertion if the witness agrees with the ' +
      'cross-examiner, including cases where both answers defeat it.';
  }

  var TEMPLATES = {
    complainant: crossExamination('respondents', 'the complainant\u2019s allegations'),
    respondents: crossExamination('complainant', 'the respondents\u2019 written versions, replies and affidavits'),
    gaps: 'Find the gaps in the evidence in the selected documents. For each party, look for:\n' +
      '- allegations or defences pleaded but not supported by any evidence;\n' +
      '- points in the pleadings that the party\u2019s evidence affidavit leaves out, only repeats without proof, or contradicts;\n' +
      '- statements in an affidavit about matters the witness does not appear to know first-hand, or that need expert evidence;\n' +
      '- documents that are referred to but not produced, and records one would expect to exist that are missing, incomplete, illegible or altered;\n' +
      '- conflicts between the affidavits and the medical records or other documents.\n\n' +
      'For each gap, say which party bears the burden on that point, why the gap matters to the outcome, and how it could ' +
      'be filled or used (a document to call for, an additional affidavit, an expert opinion, or a question in ' +
      'cross-examination). Cite the page for what you rely on. List the most important gaps first. Where something may only ' +
      'be missing from the documents you were given, say so and do not assume that it does not exist. If no evidence ' +
      'affidavit has been filed or selected, say that.\n\n' +
      'Update the allegations with the evidence for and against, linking the reports.',
    information: 'You are advising the complainant. Identify what is still unknown that matters to the case: places where the ' +
      'allegations outrun the documents, events or times that are unaccounted for, and points where the accounts conflict. ' +
      'For each unknown:\n' +
      '1. Say why it matters, and which answer would help or hurt the complainant.\n' +
      '2. List the records that would settle it and are likely to be with the respondents or a third party, for an ' +
      'application for production of documents. Describe each precisely, with the page showing that it probably exists.\n' +
      '3. Draft interrogatories on the assumption that the respondents see them all at once and can coordinate their ' +
      'answers. Ask each respondent separately for specific names, times, values and sources of knowledge, which can be ' +
      'checked against records and each other. Make \u201cnot recorded\u201d or \u201cdo not recall\u201d useful admissions.\n' +
      '4. Draft cross-examination questions on the assumption that the witness does not know them or their order. Use short ' +
      'questions, one fact each. Commit the witness to an account before putting the contradicting document to them, and ' +
      'say what to ask next for each likely answer.\n\n' +
      'Mark any question whose likely answer could damage the complainant\u2019s case. Cite the page for what you rely on. ' +
      'List first the unknowns that could change the outcome.',
    disproven: 'Identify the allegations of wrongdoing, impropriety or negligence that do not stand, either because the evidence ' +
      'suggests that the complainant was mistaken about what happened, or because what was done is permitted by the ' +
      'protocols, guidelines or law that applied at the time.\n\n' +
      'For each, quote the allegation and say which of these two reasons applies. If the complainant was mistaken, set ' +
      'out the evidence that shows what really happened. If the practice is permitted, name the protocol, guideline or ' +
      'law, say what it allows and on what conditions, and check from the records whether those conditions were met. ' +
      'Then give the complainant\u2019s best answer, and say how firmly the allegation is disproven.\n\n' +
      'Do not count an allegation as disproven merely because it has not been proved: list those separately. Do not ' +
      'rely on a protocol you have not been able to check; say that it needs checking. Cite the page for what you rely on.\n\n' +
      'Update the allegations with the evidence for and against, linking the reports.',
    advisor: 'Write a report listing the key findings of negligence for an expert doctor to confirm. These can include ' +
      'questions about any failures, errors, omissions or abuse. Be very concise. For each finding, give what is to be ' +
      'discussed, the evidence that supports it, and any protocols or research papers whose positions were departed from. ' +
      'List the findings in order, from the most convincing to the least.\n\n' +
      'Include all partially proven findings, even where causation is not known and where full proof is not available, ' +
      'provided that what is suspected (such as the possible omission of a necessary procedure) would, if proof that ' +
      'it happened were obtained, be a deviation from protocols or any other serious lapse or abuse.',
    affidavit: 'Write a report that is a draft evidence affidavit. Begin with its introductory text. Then give the witness ' +
      'statements, setting out the key findings of negligence (these can include any failures, errors, omissions or abuse). ' +
      'Be very concise. In each statement, give the matter of negligence, the evidence that supports it, and any protocols ' +
      'or research papers whose positions were departed from. List the statements in order of causal importance, and of ' +
      'two that matter equally, the more convincing first. End with a template for the verifying affidavit.\n\n' +
      'Include all partially proven findings, even where causation is not known and where full proof is not available, ' +
      'provided that what is suspected (such as the possible omission of a necessary procedure) would, if proof that ' +
      'it happened were obtained, be a deviation from protocols or any other serious lapse or abuse. Word each of these no more strongly than the evidence allows ' +
      '(for example, \u201cthe records indicate\u201d or \u201cmay have contributed\u201d).',
    causation: 'Write a separate report analysing the probability of causation. This is a civil case, so causation need only be shown on the balance of probabilities: that it is more likely than not (above 50%) that the failures caused the harm.' + '\n\n' +
      'Set out the harm, and each issue of care that could have caused it: departures from protocols or from accepted best practice in the literature, and failures of omission or commission. Say how firmly the records prove each one.' + '\n\n' +
      'Then make a formal Bayesian calculation. For patients like this one (symptoms, history, comorbidities and age group), take from published studies the risk of the harm with proper care and the risk with each failure (or the relative risk, odds ratio or likelihood ratio). Allow for every other possible cause, including the patient\u2019s own illness. The rate at which such patients suffer the harm is not enough by itself: what matters is how much each failure raised it. For a single failure, the probability that it caused the harm is about (RR \u2212 1) / RR, so it exceeds 50% only if the failure more than doubled the risk; say what that assumes.' + '\n\n' +
      'Work out each failure\u2019s probability of causation and that of all of them together. Do not simply add them up: allow for failures that overlap or depend on one another, and count nothing twice.' + '\n\n' +
      'For every figure give the study, the page or table, the patients studied and how they differ from this one. Never make up or guess a figure without saying that it is an assumption. Give ranges, show the arithmetic, and show how the result changes with the doubtful figures. State the assumptions, and give the other side\u2019s best attack on each.' + '\n\n' +
      'Say plainly whether the figures show more than 50%, do not show it, or cannot settle it, and what further evidence or expert opinion would. If it cannot be shown, say whether a material contribution to the harm or the loss of a chance of recovery might still count in law, as a point for a lawyer to check.' + '\n\n' +
      'Also identify what proofs and evidence, (or admissions obtained through interrogatories or cross-examination), ' +
      'if obtained, would strengthen the probability of the causation to be proven, what proofs and evidence or admissions ' +
      'might weaken it.',
    blackout: 'Black out the personal information in the selected documents: whatever identifies the patient, any of their ' +
      'relatives, and anyone attending or signing for them (names, addresses, phone numbers, email addresses, identity, ' +
      'hospital, registration, insurance and bill numbers, dates of birth, signatures, photographs and barcodes). Leave ' +
      'the clinical facts, the dates of events, and the names of doctors, staff and the hospital. Check every page, and ' +
      'list the pages I should check by eye.',
    negligence: 'You are advising the patient (the complainant). Analyse the documents to identify any instances of ' +
      'negligence or violation of medical protocols by the hospital. Try and find any protocols, legislation, regulations ' +
      'or rules (including NABH standards) that were violated. You can use research papers on safety and medical outcomes ' +
      'whose findings go against the hospital\u2019s acts of omission or commission. Take care to check that the protocols, ' +
      'papers, etc., were in force at the time of the events (British and American protocols are usually accepted in ' +
      'India, but give Indian ones first where there are any). Attempt to prove that the damage, suffering, injury or ' +
      'death to the patient was caused by the negligence (causation). Write reports about the issues of neglect and how ' +
      'strongly causation can be proved by the available evidence, pointing to the relevant pages, and giving the ' +
      'hospital\u2019s best answer to each issue. Classify the reports as main (where causality is most strongly ' +
      'established), supporting (matters of negligence where the errors could have contributed to the main issues) and ' +
      'minor (errors which may have had little impact on outcomes). Update the allegations with the evidence for and against, linking the reports.',
    defence: 'You are advising the hospital (the respondents). Analyse the documents (medical records, and the ' +
      'complainant\u2019s plaint, evidence and allegations) to identify any places where negligence or violation of ' +
      'medical protocols by the hospital is alleged or may be alleged. Try and find any protocols, legislation, ' +
      'regulations, rules or research findings that permit the acts of omission or commission concerned. Take care to ' +
      'check that the protocols, papers, etc., were in force at the time of the events (British and American protocols ' +
      'are usually accepted in India, but give Indian ones first where there are any). Attempt to prove that the damage, ' +
      'suffering, injury or death to the patient was not caused by any act or omission of the hospital (causation). ' +
      'Write reports to show that what was done or not done was permissible, being one of several accepted choices, ' +
      'pointing to the relevant pages. Where an act or omission cannot be shown to have been within protocols or accepted ' +
      'procedure, say so plainly, and attempt to show that it was not likely to have caused the damage, perhaps because ' +
      'the damage could have had other causes, such as the patient\u2019s own illness. In each report, give the ' +
      'complainant\u2019s best answer to the defence. Classify the reports as main-defences (where the strongest ' +
      'allegations of negligence are refuted), supporting-defences (where supporting allegations are refuted) and ' +
      'minor-defences (where minor alleged errors are refuted). Update the allegations with the evidence for and against, linking the reports. ' +
      'Where something may be alleged but has not been, and there is evidence supporting it, add it as a new allegation ' +
      'whose title begins \u201cPotential:\u201d, with the evidence for and against. Do not change the wording of those recorded.'
  };

  function useTemplate(name) {
    var box = $('question');
    var own = box.value.trim() && !Object.keys(TEMPLATES).some(function (k) { return TEMPLATES[k] === box.value; });
    if (own && !window.confirm('Replace what you have typed with this template?')) return;
    box.value = TEMPLATES[name];
    askProblem('');
    showButtons();
    box.style.height = 'auto';
    box.style.height = box.scrollHeight + 2 + 'px';
    box.focus();
  }

  // Only one full analysis runs at a time: while one does, the button is off and says until when.
  var starting = false, analysing = null, asking = false, noCauses = false;
  // Both buttons under the question stay off until one is typed.
  $('question').removeAttribute('maxlength');  // for a page still served with it
  var questionWarning = overWarning($('question'), QUESTION_CHARS);
  $('askProblem').parentNode.insertBefore(questionWarning.said, $('askProblem').nextSibling);

  function showButtons() {
    questionWarning.tell();  // here, as templates and restored drafts fill the box without an input event
    var unfit = !$('question').value.trim() || over($('question'), QUESTION_CHARS) > 0;
    $('ask').disabled = unfit || asking || noCauses;
    $('full').disabled = unfit || starting || !!analysing;
  }

  function showRunning(analysis) {
    if (analysis !== undefined) analysing = analysis;
    showButtons();
    var a = analysing;
    $('running').hidden = !a || $('full').hidden;
    if (!a) return;
    var what = a.think ? 'Think harder run' : 'full agentic analysis';
    $('running').textContent = (a.mine ? 'Your ' + what + ' of ' + (a.here ? 'this' : 'another') + ' cause is running.'
      : 'Another user’s ' + what + ' is running.') + ' Only one agentic analysis or Think harder run may go at a time' +
      (a.mine ? '. ' : ': you can start yours after the other user’s is over. ') +
      (a.resume_at && a.limit ? limitReached(a.limit) + ' It refreshes at about ' + when(a.resume_at) +
        ', when it resumes. ' : '') +
      (a.ends ? 'It should end by about ' + when(a.ends) + ': a rough estimate, sooner if the findings are settled early, ' +
        'later if they need more rounds or usage limits pause it.' : '');
  }

  var STATES = { queued: 'Waiting its turn', running: 'Working', waiting: 'Needs your reply', paused: 'Paused',
                 done: 'Answered', failed: 'Failed', stopped: 'Stopped' };

  // A green border shows that a control's command was taken. The box may be redrawn as a result, with another button
  // in the pressed one's place (Resume for Pause), so which to flash is noted and applied to whatever is then there.
  var flash = null;
  function showFlash() {
    if (!flash || Date.now() > flash.until || !shown[flash.id]) return;
    var box = shown[flash.id].box, target = box.querySelector('[data-c="' + flash.key + '"]') || box;
    target.classList.add('ai-ok');
  }
  function taken(id, key) {
    flash = { id: id, key: key, until: Date.now() + 1500 };
    showFlash();
  }

  // What a question has done besides opening pages: without it a long search or script looks like nothing happening.
  function activity(job) {
    var a = job.activity || {};
    return [['reports', 'report', 'read'], ['searches', 'search', 'made'], ['scripts', 'script', 'run']]
      .filter(function (k) { return a[k[0]]; })
      .map(function (k) { return a[k[0]] + ' ' + (a[k[0]] === 1 ? k[1] : k[0]) + ' ' + k[2]; })
      .join(', ') || null;
  }

  function jobBox(job) {
    var active = ['queued', 'running', 'waiting', 'paused'].indexOf(job.state) >= 0;
    var mine = !job.by;  // else someone else's, of this cause, to read (and, an analysis, for its owner to stop)
    var about = [job.by ? (job.full ? 'Run by ' : 'Asked by ') + job.by : job.shared ? 'Shared with this workspace' : null, job.cause, job.full ? 'Sonnet and Opus' : job.model === 'opus' ? 'Opus' : 'Sonnet', new Date(job.created_at).toLocaleString(),
                 job.auto && !job.full ? job.pages_read + ' of ' + job.pages_total + ' pages in the cause read, as Claude chose'
                   : job.pages_read + ' of ' + job.pages_total + ' selected pages read',
                 job.full ? null : activity(job),
                 job.full ? 'Full agentic analysis, session ' + job.full.sessions : null,
                 job.full && active ? (job.full.round ? 'round ' + job.full.round + ': ' : '') +
                   (job.full.agent === 'Reviewer' ? 'the Reviewer is testing the findings and asking questions'
                                                      : DOING[job.full.phase]) : null]
      .filter(Boolean).join(' · ');
    var children = [
      el('div', { 'class': 'ai-job-head' }, [el('h2', { text: job.question }),
                                             el('span', { 'class': 'ai-state ' + job.state, text: STATES[job.state] })]),
      el('div', { 'class': 'ai-muted', text: about })
    ];
    if (job.follows) children.push(el('div', { 'class': 'ai-exchange ai-muted', text: 'Follow-up to: ' + job.follows }));
    if (job.state === 'paused' && job.resume_at) {
      children.push(el('div', { 'class': 'ai-exchange ai-limit', role: 'status', text: job.limit
        ? limitReached(job.limit) + ' It refreshes at about ' + when(job.resume_at) + ', and this then resumes by itself.'
        : 'Carries on after ' + when(job.resume_at) + '.' }));
    }
    if (active && job.pages_total) {
      var bar = el('div');
      bar.style.width = Math.round(100 * job.pages_read / job.pages_total) + '%';
      children.push(el('div', { 'class': 'ai-progress', 'aria-hidden': 'true' }, [bar]));
    }
    if (job.state !== 'done') {
      children.push(el('ul', { 'class': 'ai-events' }, job.events.map(function (e) { return el('li', { text: e.text }); })));
    }
    job.clarifications.forEach(function (c) {
      children.push(el('div', { 'class': 'ai-exchange' }, [
        el('div', { 'class': 'ai-muted', text: 'Claude asked: ' + c.question.replace(/\*\*/g, '') }),
        el('div', { text: (mine ? 'You replied: ' : 'They replied: ') + c.answer })]));
    });
    if (job.full) analysis(job).forEach(function (part) { children.push(part); });
    if (job.full && active && mine) {
      job.full.team.forEach(function (t) { children.push(el('div', { 'class': 'ai-exchange', text: 'You told the team: ' + t })); });
      var note = el('textarea', { 'data-k': 'note', 'aria-label': 'Tell the team something',
                                  placeholder: 'Tell the team something; it is taken up from the next session' });
      children.push(el('div', { 'class': 'ai-follow' }, [note, writing('note:' + job.id, note), overWarning(note, REPLY_CHARS).said,
        el('button', { type: 'button', 'class': 'btn', 'data-c': 'send', text: 'Send', onclick: function () {
          if (!note.value.trim() || over(note, REPLY_CHARS) > 0) return;
          submit('note:' + job.id, note, this, '/ai/api/job/' + job.id + '/note', { text: note.value })
            .then(function () { taken(job.id, 'send'); refresh(); }).catch(function () {});
        } })]));
    }
    if (job.state === 'waiting' && job.asking && mine) {
      var reply = el('textarea', { 'data-k': 'reply', 'aria-label': 'Your reply' });
      children.push(el('div', { 'class': 'ai-ask' }, [markdown(job.asking.question), reply, writing('reply:' + job.id, reply), overWarning(reply, REPLY_CHARS).said,
        el('button', { type: 'button', 'class': 'ai-primary', text: 'Reply', onclick: function () {
          if (over(reply, REPLY_CHARS) > 0) return;
          submit('reply:' + job.id, reply, this, '/ai/api/job/' + job.id + '/reply', { text: reply.value })
            .then(function () { taken(job.id, 'reply'); refresh(); }).catch(function () {});
        } })]));
    }
    // A report says it all: its link is enough, without the summary and sources here too. After an update, a note of a
    // sentence or two on what changed is shown.
    var written = job.full && job.full.reports.length;
    if (job.answer && !job.reports.length && !written) {
      var sources = job.answer.citations.length ? citations(job) : null;
      children.push(markdown(job.answer.text, sources && sources.show));
      if (sources) children.push(sources.node);
    } else if (job.answer && !job.wrote_report && !written && job.answer.text.length <= 600) {
      children.push(markdown(job.answer.text));
    }
    job.reports.forEach(function (r) {
      if (r.deleted) {
        children.push(el('p', { 'class': 'ai-muted' }, [deletedReport(r)]));
        return;
      }
      children.push(el('p', null, [el('a', { 'class': 'btn', href: '/reports?report=' + r.id, target: '_blank',
                                              text: 'Open the report: ' + r.name })]));
    });
    (job.proposals || []).forEach(function (p, i) {
      var rows = [el('strong', { text: 'Proposed change to the allegation: ' + p.title })];
      p.changes.forEach(function (c) {
        rows.push(el('div', { 'class': 'ai-change' }, [
          el('div', { 'class': 'ai-muted', text: c.label }),
          el('div', { text: 'Now: ' + (c.old || '(nothing)') }),
          el('div', { 'class': 'ai-new', text: 'Proposed: ' + c['new'] })]));
      });
      if (p.state !== 'pending') {
        rows.push(el('p', { 'class': 'ai-muted', text: { overwritten: 'You overwrote the allegation.',
          'saved as new': 'You saved it as a new allegation; the old one is unchanged.', left: 'You left it as it was.' }[p.state] }));
      } else {
        var complaint = el('p', { 'class': 'ai-muted', role: 'alert' });
        rows.push(el('div', { 'class': 'ai-choices' }, [['overwrite', 'Overwrite'], ['new', 'Create a new one'], ['leave', 'Leave it']]
          .map(function (choice) {
            return el('button', { type: 'button', 'class': 'btn', text: choice[1], onclick: function () {
              call('/ai/api/job/' + job.id + '/proposal/' + i, { method: 'POST', body: { choice: choice[0] } })
                .then(refresh).catch(function (e) { complaint.textContent = e.message; });
            } });
          })));
        rows.push(complaint);
      }
      children.push(el('div', { 'class': 'ai-proposal' }, rows));
    });
    if (job.allegations_changed || (job.proposals || []).length) {
      children.push(el('p', null, [el('a', { 'class': 'btn', href: '/allegations', target: '_blank',
                                             text: 'Open the allegations' })]));
    }
    if (job.think && ['queued', 'running', 'paused'].indexOf(job.state) >= 0) {
      children.push(el('p', { 'class': 'ai-muted', text: 'Thinking harder: ' + job.think.title + '.' }));
      if (mine && job.think.can_finish && !job.think.finishing) {
        children.push(el('p', null, [el('button', { type: 'button', 'class': 'btn', text: 'Give me the result now',
          title: 'Writes up the case as it stands after the turn now under way', onclick: function () {
            call('/ai/api/job/' + job.id + '/think-finish', { method: 'POST', body: {} })
              .then(refresh).catch(function (e) { problem(e.message); });
          } })]));
      }
    }
    var follow = null, write = null;
    var unasked = function () { return false; };  // is there a follow-up typed and not yet asked?
    if (mine && job.state === 'done' && job.answer && !job.reports.length && !written) {
      write = el('button', { type: 'button', 'class': 'btn', text: 'Write a report',
                             title: 'A report on this and the questions before it, quoting the documents and highlighting what it quotes',
                             onclick: function () {
        write.disabled = true;
        problem('');
        call('/ai/api/job/' + job.id + '/report', { method: 'POST', body: {} }).then(function (made) {
          goTo = made.id;
          refresh();
        }).catch(function (e) { write.disabled = false; problem(e.message); $('problem').scrollIntoView({ block: 'center' }); });
      } });
    }
    if (mine && job.state === 'done' && job.answer) {
      var more = el('textarea', { 'data-k': 'more', 'aria-label': 'Your follow-up question',
                                  placeholder: 'Ask more about this answer, using the same material' });
      var send = el('button', { type: 'button', 'class': 'ai-primary', text: 'Ask', onclick: function () {
        if (!more.value.trim() || over(more, QUESTION_CHARS) > 0) return;
        problem('');
        submit('more:' + job.id, more, send, '/ai/api/job/' + job.id + '/follow-up', { question: more.value }).then(function (made) {
          goTo = made.id;
          form.hidden = true;
          refresh();
        }).catch(function () {});
      } });
      var form = el('div', { 'class': 'ai-follow' }, [more, writing('more:' + job.id, more), overWarning(more, QUESTION_CHARS).said, send]);
      form.hidden = !more.value;  // open if something typed here was never sent
      children.push(form);
      follow = el('button', { type: 'button', 'class': 'btn', text: 'Ask a follow-up', onclick: function () {
        form.hidden = !form.hidden;
        if (!form.hidden) more.focus();
      } });
      unasked = function () { return !form.hidden && !!more.value.trim(); };
      // Once something is typed the box is not to be closed by this button, which is easily pressed in place of "Ask"
      var guard = function () {
        follow.disabled = unasked();
        follow.classList.toggle('disabled', follow.disabled);  // greyed, as style.css does for .btn.disabled
      };
      more.addEventListener('input', guard);
      guard();
    }
    var again = job.think && job.think.can_continue, harder = null;
    if (mine && job.state === 'done' && (job.offer_think || again)) {
      var rounds = (again ? job.think.more_rounds + ' more' : 'up to 5') + ' rounds';
      harder = el('button', { type: 'button', 'class': 'btn ai-think', text: again ? 'Continue for ' + rounds : 'Think harder with agents',
                              onclick: function () {
        confirmThink(again ? job.think.kind : job.offer_think, rounds).then(function (go) {
          if (!go) return;
          harder.disabled = true;
          problem('');
          return call('/ai/api/job/' + job.id + '/think', { method: 'POST', body: {} }).then(function (made) {
            goTo = made.id;
            refresh();
          });
        }).catch(function (e) { harder.disabled = false; problem(e.message); });
      } });
    }
    var hold = null;
    var held = job.state === 'paused' && !job.resume_at || job.state === 'failed' && !!job.full;
    if (mine && (job.full || job.think) && (held || ['queued', 'running', 'paused'].indexOf(job.state) >= 0)) {
      hold = el('button', { type: 'button', 'class': 'btn', 'data-c': 'hold', text: held ? 'Resume' : 'Pause', onclick: function () {
        call('/ai/api/job/' + job.id + (held ? '/resume' : '/pause'), { method: 'POST' })
          .then(function () { taken(job.id, 'hold'); refresh(); }).catch(function (e) { problem(e.message); });
      } });
    }
    var wrap = null;
    if (job.full && active && job.full.can_wrap_up) {
      wrap = el('button', { type: 'button', 'class': 'btn', 'data-c': 'wrap', text: 'Write the reports now',
                            title: 'No more rounds: the reports are written from the findings as they stand', onclick: function () {
        if (!window.confirm('Stop the rounds of questions and checks, and write the reports from the findings as they stand?')) return;
        wrap.disabled = true;
        call('/ai/api/job/' + job.id + '/wrap-up', { method: 'POST' })
          .then(function () { taken(job.id, 'wrap'); refresh(); }).catch(function (e) { wrap.disabled = false; problem(e.message); });
      } });
    }
    var share = !job.can_share ? null : el('button', { type: 'button', 'class': 'btn', text: 'Share', onclick: function () {
      if (!window.confirm('Share this question, and the others in its thread, with everyone who has this workspace: its ' +
          'owner and the other collaborators?\n\nThose who can open the documents and reports used will be able to read ' +
          'the questions and answers. This cannot be undone.')) return;
      share.disabled = true;
      problem('');
      call('/ai/api/job/' + job.id + '/share', { method: 'POST' }).then(function (done) {
        if (done.hidden) window.alert(done.hidden + ' of the ' + done.shared + ' in the thread will stay hidden from the ' +
          'others: what is blacked out in the documents has changed since, or you can no longer open everything used.');
        refresh();
      }).catch(function (e) { share.disabled = false; problem(e.message); $('problem').scrollIntoView({ block: 'center' }); });
    } });
    var foot = el('div', { 'class': 'ai-job-foot' }, [
      wrap,
      write,
      follow,
      harder,
      share,
      hold,
      job.has_record ? el('a', { 'class': 'btn', href: '/ai/api/job/' + job.id + '/activity', target: '_blank',
                                 text: 'Show activity' }) : null,
      !mine && !(active && job.can_stop) ? null : el('button', { type: 'button', 'class': 'btn', 'data-c': 'stop', text: active ? 'Stop' : 'Delete', onclick: function () {
        if (!mine && !window.confirm('Stop ' + job.by + '’s analysis? It cannot be carried on afterwards.')) return;
        if (!active && !window.confirm('Delete this question and its answer?')) return;
        call('/ai/api/job/' + job.id + (active ? '/stop' : ''), { method: active ? 'POST' : 'DELETE' })
          .then(function () { taken(job.id, 'stop'); refresh(); }).catch(function (e) { problem(e.message); });
      } })]);
    // Another button, with a follow-up still unasked: checked before that button hears the click. The text stays.
    foot.addEventListener('click', function (event) {
      var pressed = event.target.closest('button');
      if (pressed && pressed !== follow && unasked() &&
          !window.confirm('You have typed a follow-up question that you haven’t asked. Go on without asking it?')) {
        event.stopPropagation();
      }
    }, true);
    children.push(foot);
    return el('article', { 'class': 'ai-card', 'data-job': job.id }, children);
  }

  // A box is rebuilt only when its job has changed, so that a reply being typed and pictures already shown stay.
  var shown = {}, threads = {};
  var lastUsage = {};  // the latest listing, for the allowance figures in it
  var goTo = null;  // the question, follow-up or report just asked for, to bring into view

  // Newest first throughout: the thread last added to comes first, and within a thread (a question and what was asked
  // from it) the latest run is on top, the question it began with at the bottom.
  function showJobs(jobs) {
    var holder = $('jobs'), seen = {}, order = [], members = {};
    jobs.forEach(function (job) {
      if (!members[job.thread]) { members[job.thread] = []; order.push(job.thread); }
      members[job.thread].push(job);
    });
    jobs.forEach(function (job) {
      var key = JSON.stringify(job);
      var old = shown[job.id];
      if (!old || old.key !== key) {
        var box = jobBox(job);
        if (old) {
          // what was typed, opened and being typed in stays so
          var focused = null;
          old.box.querySelectorAll('textarea[data-k], details[data-k]').forEach(function (was) {
            var is = box.querySelector(was.tagName + '[data-k="' + was.dataset.k + '"]');
            if (!is) return;
            if (was.tagName === 'DETAILS') { is.open = was.open; return; }
            is.value = was.value;
            if (was === document.activeElement) focused = [is, was.selectionStart, was.selectionEnd];
            if (was.parentNode.className === 'ai-follow') is.parentNode.hidden = was.parentNode.hidden;
          });
          old.box.replaceWith(box);
          if (focused) { focused[0].focus({ preventScroll: true }); focused[0].setSelectionRange(focused[1], focused[2]); }
        }
        shown[job.id] = { key: key, box: box };
      }
      seen[job.id] = true;
    });
    order.forEach(function (id, i) {
      var thread = threads[id] || (threads[id] = el('section', { 'class': 'ai-thread' }));
      members[id].forEach(function (job, n) {
        var box = shown[job.id].box;
        if (thread.children[n] !== box) thread.insertBefore(box, thread.children[n] || null);
      });
      if (holder.children[i] !== thread) holder.insertBefore(thread, holder.children[i] || null);
    });
    Object.keys(shown).forEach(function (id) {
      if (!seen[id]) { shown[id].box.remove(); delete shown[id]; }
    });
    Object.keys(threads).forEach(function (id) {
      if (!members[id]) { threads[id].remove(); delete threads[id]; }
    });
    showFlash();
    if (goTo && shown[goTo]) {
      shown[goTo].box.scrollIntoView({ behavior: 'smooth', block: 'start' });
      goTo = null;
    }
  }

  // The subscription's allowances, as Claude reported them while last answering.
  function showUsage(usage, ceiling) {
    var box = $('usage');
    box.hidden = !usage;
    if (!usage) return;
    box.textContent = '';
    [['five_hour', '5-hour limit'], ['seven_day', 'Weekly limit']].forEach(function (pair) {
      var w = usage.windows[pair[0]];
      if (!w) return;
      var over = w.resets_at && w.resets_at * 1000 <= Date.now();
      var used = over ? 0 : Math.round(100 * w.used);
      var bar = el('div', { 'class': used >= ceiling * 100 ? 'high' : '' });
      bar.style.width = Math.min(used, 100) + '%';
      var when = over ? 'has reset since the last reading' : w.resets_at ? 'resets ' + new Date(w.resets_at * 1000).toLocaleString([], {
        weekday: 'short', hour: 'numeric', minute: '2-digit' }) : '';
      box.appendChild(el('div', {}, [
        el('div', { 'class': 'ai-muted', text: pair[1] + ': ' + (over ? '' : used + '% used, ') + when }),
        el('div', { 'class': 'ai-progress', 'aria-hidden': 'true' }, [bar])]));
    });
    box.appendChild(el('p', { 'class': 'ai-muted', text: 'As of ' + new Date(usage.at).toLocaleString() +
      '. Updated when a question runs. Questions pause at ' + Math.round(ceiling * 100) + '%.' }));
  }

  // Only the chosen cause's questions are shown.
  function refresh() {
    clearTimeout(timer);
    var cause = $('cause').value;
    var sent = held;  // what this request says is held, which a "same" in its answer refers to
    var have = Object.keys(sent).map(function (id) { return id + ':' + sent[id].v; }).join(',');
    call('/ai/api/jobs' + (cause ? '?cause=' + encodeURIComponent(cause) + '&have=' + have : '')).then(function (data) {
      if (cause !== $('cause').value) return;
      data.jobs = data.jobs.map(function (j) { return j.same ? sent[j.id] : j; });
      held = {};
      data.jobs.forEach(function (j) { held[j.id] = j; });
      if (pollProblem && $('problem').textContent === pollProblem) problem('');
      pollProblem = '';
      showJobs(data.jobs);
      showUsage(data.usage, data.ceiling);
      lastUsage = data;
      showRunning(data.analysis);
      var has = function (states) { return data.jobs.some(function (j) { return states.indexOf(j.state) >= 0; }); };
      var busy = has(['queued', 'running']);
      // a paused one, or someone else's analysis, is looked at now and then: to see it resume, or the button come back
      if (busy || has(['paused']) || data.analysis) timer = setTimeout(refresh, busy ? 3000 : 30000);
    }).catch(function (e) {  // try again: one lost answer must not end the watching of an analysis
      pollProblem = e.message;
      problem(e.message);
      clearTimeout(timer);
      timer = setTimeout(refresh, 10000);
    });
  }

  $('memory').addEventListener('toggle', function () { if ($('memory').open) loadMemory(); });

  // The voice assistant's, when it has started something (`started` is its job, to bring into view) or heard of news
  window.AiHooks = { refresh: function (started) { if (started) goTo = started; refresh(); } };

  ['documents', 'reports'].forEach(function (kind) {
    $(kind + 'All').addEventListener('change', function () {
      var on = this.checked;
      shownBoxes(kind).forEach(function (b) {
        b.checked = on;
        b.indeterminate = false;
      });
      countChosen();
    });
  });
  ['documents', 'reports'].forEach(function (id) { $(id).addEventListener('change', countChosen); });
  ['documents', 'reports'].forEach(function (kind) {
    $(kind + 'Search').addEventListener('input', function () { search(kind); countChosen(); });
  });
  $('privacyDialog').showModal();
  $('question').addEventListener('input', function () {
    if ($('cause').value) keep('question:' + $('cause').value, this.value);
    showButtons();
  });
  showButtons();  // the browser may have restored what was typed
  $('ask').addEventListener('click', ask);
  document.querySelectorAll('[data-template]').forEach(function (b) {
    b.addEventListener('click', function () { useTemplate(b.dataset.template); });
  });
  $('full').addEventListener('click', fullAnalysis);
  call('/ai/api/causes').then(function (data) {
    // The cause is the one picked in the title bar elsewhere; there is no choosing it here. A link to one question
    // (?cause=&job=, the voice assistant's way here) shows that question's cause.
    var wanted = new URLSearchParams(location.search);
    var find = function (id) { return data.causes.filter(function (c) { return c.id === id; })[0]; };
    var cause = find(wanted.get('cause')) || find(data.default) || data.causes[0];
    if (cause) {
      $('cause').value = cause.id;
      $('causeTitle').textContent = cause.title;
      if (!$('question').value) $('question').value = draft('question:' + cause.id);
    }
    goTo = wanted.get('job');
    $('full').hidden = !data.agent;
    document.querySelectorAll('[data-template][data-agent]').forEach(function (b) { b.hidden = !data.agent; });
    showRunning();
    if (!data.runner) problem('The AI runner isn’t set up on this server, so questions can’t be asked yet.');
    if (!data.causes.length) {
      problem('There are no causes in this workspace.');
      noCauses = true;
      showButtons();
    }
    loadMaterials();
    refresh();
  }).catch(function (e) { problem(e.message); });
})();
