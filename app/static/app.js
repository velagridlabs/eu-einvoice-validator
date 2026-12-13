/* EuroInvoice Shield — progressive enhancement. The page is fully server-rendered without this file. */
(function () {
  "use strict";

  var root = document.documentElement;
  root.classList.add("js");
  var reduceMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var sampleCache = {};

  function $(sel, ctx) { return (ctx || document).querySelector(sel); }
  function $all(sel, ctx) { return Array.prototype.slice.call((ctx || document).querySelectorAll(sel)); }

  function statusClass(status) {
    return status === "PASS" ? "is-pass" : status === "WARN" ? "is-warn" : "is-fail";
  }

  function fetchSample(id) {
    if (sampleCache[id]) { return Promise.resolve(sampleCache[id]); }
    return fetch("/api/v1/samples/" + encodeURIComponent(id), { headers: { Accept: "application/json" } })
      .then(function (r) { if (!r.ok) { throw new Error("HTTP " + r.status); } return r.json(); })
      .then(function (data) { sampleCache[id] = data.xml; return data.xml; });
  }

  /* ------------------------------------------------------------ Sandbox gauge */
  var sandbox = $("[data-sandbox]");
  var arc = $("[data-gauge-arc]");
  var scoreEl = $("[data-gauge-score]");
  var countFrame = 0;

  function animateScore(target) {
    if (!scoreEl) { return; }
    var start = parseInt(scoreEl.textContent, 10) || 0;
    cancelAnimationFrame(countFrame);
    if (reduceMotion || start === target) { scoreEl.textContent = String(target); return; }
    var t0 = performance.now();
    var dur = 520;
    function step(now) {
      var p = Math.min(1, (now - t0) / dur);
      var eased = 1 - Math.pow(1 - p, 3);
      scoreEl.textContent = String(Math.round(start + (target - start) * eased));
      if (p < 1) { countFrame = requestAnimationFrame(step); }
    }
    countFrame = requestAnimationFrame(step);
  }

  function applyInstrument(tab) {
    var d = tab.dataset;
    var cls = statusClass(d.status);
    if (arc) {
      arc.classList.remove("is-pass", "is-warn", "is-fail");
      arc.classList.add(cls);
      arc.setAttribute("stroke-dashoffset", d.offset);
    }
    animateScore(parseInt(d.score, 10) || 0);
    var pill = $("[data-status-pill]");
    if (pill) {
      pill.textContent = d.status;
      pill.classList.remove("is-pass", "is-warn", "is-fail");
      pill.classList.add(cls);
    }
    var map = { profile: d.profile, "doc-id": d.docId, "doc-amount": d.docAmount, checks: d.checks, ms: d.ms };
    Object.keys(map).forEach(function (key) {
      var el = $('[data-out="' + key + '"]', sandbox);
      if (el && map[key] !== undefined) { el.textContent = map[key]; }
    });
  }

  function selectTab(tab, focus) {
    if (!sandbox || !tab) { return; }
    $all(".sb-tab", sandbox).forEach(function (t) {
      var on = t === tab;
      t.setAttribute("aria-selected", on ? "true" : "false");
      t.tabIndex = on ? 0 : -1;
      var panel = document.getElementById(t.getAttribute("aria-controls"));
      if (panel) { panel.hidden = !on; }
    });
    applyInstrument(tab);
    sandbox.classList.toggle("is-user", tab.hasAttribute("data-user-tab"));
    var strip = tab.parentNode;
    if (strip && strip.scrollWidth > strip.clientWidth) {
      var sr = strip.getBoundingClientRect();
      var tr = tab.getBoundingClientRect();
      if (tr.right > sr.right || tr.left < sr.left) {
        var delta = tr.right > sr.right ? tr.right - sr.right + 14 : tr.left - sr.left - 14;
        if (strip.scrollBy) { strip.scrollBy({ left: delta, behavior: reduceMotion ? "auto" : "smooth" }); }
        else { strip.scrollLeft += delta; }
      }
    }
    if (focus) { tab.focus(); }
  }

  if (sandbox) {
    var tabs = $all(".sb-tab", sandbox);
    tabs.forEach(function (tab) {
      tab.tabIndex = tab.getAttribute("aria-selected") === "true" ? 0 : -1;
      tab.addEventListener("click", function () { selectTab(tab, false); });
      tab.addEventListener("keydown", function (e) {
        if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") { return; }
        var visible = $all(".sb-tab", sandbox).filter(function (t) { return !t.hidden; });
        var i = visible.indexOf(tab) + (e.key === "ArrowRight" ? 1 : -1);
        selectTab(visible[(i + visible.length) % visible.length], true);
        e.preventDefault();
      });
    });
  }

  function renderUserResult(result, httpStatus, pdfMeta) {
    var tab = $("[data-user-tab]");
    var panel = $("[data-user-panel]");
    if (!tab || !panel) { return; }
    var path = $("[data-sb-path]");
    if (path) { path.textContent = pdfMeta ? "POST /api/v1/validate-pdf" : "POST /api/v1/validate"; }
    var doc = result.document;
    tab.dataset.score = String(result.score);
    tab.dataset.status = result.status;
    tab.dataset.offset = String(100 - Math.max(0, Math.min(100, result.score)));
    tab.dataset.profile = result.detected_profile || ("Rejected · HTTP " + httpStatus);
    tab.dataset.checks = String(result.checks_passed);
    tab.dataset.ms = String(result.elapsed_ms);
    tab.dataset.docId = doc ? (doc.id || "—") : "—";
    tab.dataset.docAmount = doc ? [doc.currency || "", doc.payable || ""].join(" ").trim() : "";
    tab.classList.remove("is-pass", "is-warn", "is-fail");
    tab.classList.add(statusClass(result.status));
    tab.hidden = false;

    panel.textContent = "";
    if (pdfMeta && pdfMeta.embedded_xml_filename) {
      var src = document.createElement("p");
      src.className = "pdf-src mono";
      src.textContent = pdfMeta.embedded_xml_filename + " · " + fmtBytes(pdfMeta.embedded_xml_bytes) +
        " from " + fmtBytes(pdfMeta.pdf_bytes) + " PDF";
      panel.appendChild(src);
    }
    var ov = result.official_validation;
    if (ov && ov.scenario) {
      var off = document.createElement("p");
      off.className = "official-src mono";
      off.textContent = ov.scenario + " · Official " + (ov.schematron_run ? "XSD/Schematron " : "XSD ") + ov.status + " · ";
      var overall = document.createElement("strong");
      overall.className = "overall overall-" + String(result.status || "").toLowerCase();
      overall.textContent = "Overall " + result.status;
      off.appendChild(overall);
      panel.appendChild(off);
    }
    if (result.identifier_warnings) {
      var idNote = document.createElement("p");
      idNote.className = "id-note";
      idNote.textContent = result.identifier_warnings.note;
      panel.appendChild(idNote);
    }
    var issues = (result.errors || []).concat(result.warnings || []);
    var list = document.createElement("ul");
    if (issues.length) {
      list.className = "diag-list";
      issues.forEach(function (issue) {
        var li = document.createElement("li");
        li.className = "diag diag-" + (issue.severity === "warning" ? "warning" : "error");
        var a = document.createElement("a");
        a.className = "diag-id mono";
        a.href = issue.url;
        a.textContent = issue.rule_id;
        var msg = document.createElement("span");
        msg.className = "diag-msg";
        msg.textContent = issue.message;
        if (issue.xpath) {
          var loc = document.createElement("span");
          loc.className = "diag-loc mono";
          loc.textContent = issue.xpath + (issue.line ? " · line " + issue.line : "");
          msg.appendChild(loc);
        }
        li.appendChild(a);
        li.appendChild(msg);
        list.appendChild(li);
      });
    } else {
      list.className = "pass-grid";
      (result.passed_rules || []).slice(0, 9).forEach(function (rid) {
        var li = document.createElement("li");
        var a = document.createElement("a");
        a.className = "pass-chip mono";
        a.href = "/rules/" + encodeURIComponent(rid);
        a.textContent = rid;
        li.appendChild(a);
        list.appendChild(li);
      });
    }
    panel.appendChild(list);
    selectTab(tab, false);
  }

  function fmtBytes(n) {
    n = Number(n) || 0;
    if (n < 1024) { return n + " B"; }
    if (n < 1048576) { return (n / 1024).toFixed(n < 10240 ? 1 : 0) + " KB"; }
    return (n / 1048576).toFixed(1) + " MB";
  }

  /* ------------------------------------------------------------ Validator form */
  var form = $("#validator-form");
  var textarea = $("#xml-input");
  var fileInput = $("#file-input");
  var fileName = $("[data-file-name]");
  var dropzone = $("[data-dropzone]");
  var pdfCard = $("[data-pdf-card]");
  var validateBtn = $("[data-validate]");
  var pendingPdf = null;
  var MAX_PDF = 5 * 1024 * 1024; // = app.limits.MAX_PDF_BYTES
  var MAX_XML = 4 * 1024 * 1024; // = app.limits.MAX_XML_BYTES (tag / line limits are checked by the server)

  function isPdf(file) {
    return !!file && (file.type === "application/pdf" || /\.pdf$/i.test(file.name || ""));
  }

  function setPdf(file) {
    pendingPdf = file;
    if (dropzone) { dropzone.classList.toggle("has-pdf", !!file); }
    if (pdfCard) { pdfCard.hidden = !file; }
    if (validateBtn) { validateBtn.textContent = file ? "Validate PDF" : "Validate XML"; }
    if (textarea) { textarea.disabled = !!file; }
    if (!file) {
      if (fileName) { fileName.textContent = "Upload"; }
      return;
    }
    $("[data-pdf-name]").textContent = file.name || "invoice.pdf";
    $("[data-pdf-sub]").textContent = fmtBytes(file.size) + " · embedded XML extracted on validate";
    if (fileName) { fileName.textContent = file.name || "PDF"; }
  }

  function loadFile(file) {
    if (!file || !textarea) { return; }
    if (isPdf(file)) {
      if (file.size > MAX_PDF) {
        setPdf(null);
        if (fileName) { fileName.textContent = "PDF over 5 MiB"; }
        return;
      }
      setPdf(file);
      return;
    }
    setPdf(null);
    if (file.size > MAX_XML) {
      textarea.value = "";
      if (fileName) { fileName.textContent = "XML over 4 MiB"; }
      return;
    }
    var reader = new FileReader();
    reader.onload = function () {
      textarea.value = String(reader.result || "");
      if (fileName) { fileName.textContent = file.name; }
    };
    reader.readAsText(file);
  }

  if (fileInput) {
    fileInput.addEventListener("change", function () { loadFile(fileInput.files && fileInput.files[0]); });
  }
  if (dropzone) {
    ["dragenter", "dragover"].forEach(function (ev) {
      dropzone.addEventListener(ev, function (e) { e.preventDefault(); dropzone.classList.add("is-dragging"); });
    });
    ["dragleave", "drop"].forEach(function (ev) {
      dropzone.addEventListener(ev, function (e) { e.preventDefault(); dropzone.classList.remove("is-dragging"); });
    });
    dropzone.addEventListener("drop", function (e) {
      var file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      loadFile(file);
    });
  }

  $all("[data-sample]").forEach(function (chip) {
    chip.addEventListener("click", function (e) {
      e.preventDefault();
      var id = chip.getAttribute("data-sample");
      fetchSample(id).then(function (xml) {
        setPdf(null);
        if (textarea) { textarea.value = xml; }
        if (fileName) { fileName.textContent = "Upload"; }
        if (fileInput) { fileInput.value = ""; }
        selectTab(document.getElementById("tab-" + id), false);
      }).catch(function () { window.location.href = chip.href; });
    });
  });

  if (form && textarea) {
    var submitBtn = $("[data-validate]", form);
    var pdfClear = $("[data-pdf-clear]");
    if (pdfClear) {
      pdfClear.addEventListener("click", function () {
        setPdf(null);
        if (fileInput) { fileInput.value = ""; }
        textarea.focus();
      });
    }
    form.addEventListener("submit", function (e) {
      var xml = textarea.value.trim();
      var pdf = pendingPdf;
      if (!xml && !pdf) { e.preventDefault(); textarea.focus(); return; }
      e.preventDefault();
      var label = submitBtn.textContent;
      submitBtn.textContent = pdf ? "Extracting…" : "Validating…";
      submitBtn.disabled = true;
      var request;
      if (pdf) {
        var fd = new FormData();
        fd.append("file", pdf, pdf.name || "invoice.pdf");
        fd.append("profile", "auto");
        request = fetch("/api/v1/validate-pdf", { method: "POST", headers: { Accept: "application/json" }, body: fd });
      } else {
        request = fetch("/api/v1/validate", {
          method: "POST",
          headers: { "Content-Type": "application/json", Accept: "application/json" },
          body: JSON.stringify({ xml: xml, profile: "auto" })
        });
      }
      request.then(function (r) {
        return r.json().then(function (body) { return { status: r.status, body: body }; });
      }).then(function (res) {
        var meta = pdf ? (res.body && res.body.pdf_extraction) || { pdf_bytes: pdf.size } : null;
        if (res.body && typeof res.body.score === "number") {
          renderUserResult(res.body, res.status, meta);
        } else {
          renderUserResult({ score: 0, status: "FAIL", checks_passed: 0, elapsed_ms: 0, errors: [
            { rule_id: "HTTP " + res.status, severity: "error", message: (res.body && res.body.detail) || "Request failed", url: "/rules" }
          ] }, res.status, meta);
        }
        if (window.innerWidth < 1080 && sandbox) { sandbox.scrollIntoView({ behavior: reduceMotion ? "auto" : "smooth", block: "start" }); }
      }).catch(function () {
        if (pdf) { textarea.disabled = false; }
        form.submit();
      }).then(function () {
        submitBtn.textContent = label;
        submitBtn.disabled = false;
      });
    });
  }

  document.addEventListener("keydown", function (e) {
    if (e.key !== "/" || e.metaKey || e.ctrlKey || e.altKey) { return; }
    var t = e.target;
    if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable)) { return; }
    if (textarea) { e.preventDefault(); textarea.focus(); }
  });

  /* ------------------------------------------------------------ API playground */
  var pg = $("[data-playground]");
  if (pg) {
    var pgTabs = $all(".pg-tab", pg);
    var badge = $("[data-pg-badge]", pg);
    var copyBtn = $("[data-copy]", pg);
    var runBtn = $("[data-run]", pg);
    var jsonOut = $("[data-pg-json]", pg);

    function selectPg(tab) {
      pgTabs.forEach(function (t) {
        var on = t === tab;
        t.setAttribute("aria-selected", on ? "true" : "false");
        document.getElementById(t.getAttribute("aria-controls")).hidden = !on;
      });
    }
    pgTabs.forEach(function (t) { t.addEventListener("click", function () { selectPg(t); }); });

    function activeCode() {
      var tab = pgTabs.filter(function (t) { return t.getAttribute("aria-selected") === "true"; })[0];
      var pane = document.getElementById(tab.getAttribute("aria-controls"));
      return pane ? pane.textContent : "";
    }

    var copyTimer = 0;
    copyBtn.addEventListener("click", function () {
      var text = activeCode();
      var done = function () {
        copyBtn.textContent = "Copied ✓";
        copyBtn.classList.add("is-copied");
        clearTimeout(copyTimer);
        copyTimer = setTimeout(function () { copyBtn.textContent = "Copy"; copyBtn.classList.remove("is-copied"); }, 1600);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(done, done);
      } else {
        var ta = document.createElement("textarea");
        ta.value = text;
        ta.setAttribute("readonly", "");
        ta.className = "visually-hidden";
        document.body.appendChild(ta);
        ta.select();
        try { document.execCommand("copy"); } catch (err) { /* ignore */ }
        document.body.removeChild(ta);
        done();
      }
    });

    runBtn.addEventListener("click", function () {
      if (runBtn.classList.contains("is-busy")) { return; }
      runBtn.classList.add("is-busy");
      badge.className = "pg-badge mono";
      badge.textContent = "running…";
      fetchSample("facturx-broken").then(function (xml) {
        var t0 = performance.now();
        return fetch("/api/v1/validate", {
          method: "POST",
          headers: { "Content-Type": "application/json", Accept: "application/json" },
          body: JSON.stringify({ xml: xml, profile: "auto" })
        }).then(function (r) {
          var ms = Math.max(1, Math.round(performance.now() - t0));
          return r.json().then(function (body) {
            badge.textContent = r.status + (r.ok ? " OK" : "") + " · " + ms + " ms";
            badge.classList.add(r.ok ? "is-ok" : "is-err");
            jsonOut.textContent = JSON.stringify(body, null, 2);
            selectPg(pgTabs[2]);
          });
        });
      }).catch(function (err) {
        badge.textContent = "network error";
        badge.classList.add("is-err");
        jsonOut.textContent = String(err);
      }).then(function () { runBtn.classList.remove("is-busy"); });
    });
  }

  /* ------------------------------------------------------------ Mandate snippet copy */
  $all("[data-snippet]").forEach(function (box) {
    var btn = $("[data-copy-snippet]", box);
    var code = $("[data-snippet-code]", box);
    if (!btn || !code) { return; }
    var timer = 0;
    btn.addEventListener("click", function () {
      var done = function () {
        btn.textContent = "Copied ✓";
        btn.classList.add("is-copied");
        clearTimeout(timer);
        timer = setTimeout(function () { btn.textContent = "Copy"; btn.classList.remove("is-copied"); }, 1600);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(code.textContent).then(done, done);
      } else { done(); }
    });
  });

  /* ------------------------------------------------------------ Lead form */
  var lead = $("[data-lead-form]");
  if (lead) {
    var msg = $("[data-lead-msg]", lead);
    var email = $("#lead-email", lead);
    lead.addEventListener("submit", function (e) {
      e.preventDefault();
      var data = {};
      new FormData(lead).forEach(function (v, k) { data[k] = String(v); });
      if (!email.value || email.value.indexOf("@") < 1) {
        email.classList.add("is-invalid");
        email.focus();
        msg.textContent = "Enter a valid work email.";
        msg.className = "micro is-err";
        return;
      }
      email.classList.remove("is-invalid");
      var btn = $("button[type=submit]", lead);
      btn.disabled = true;
      fetch("/api/v1/leads", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify(data)
      }).then(function (r) {
        return r.json().then(function (body) { return { ok: r.ok, body: body }; });
      }).then(function (res) {
        msg.textContent = res.body.message || res.body.detail || (res.ok ? "Thanks." : "Please try again.");
        msg.className = "micro " + (res.ok ? "is-ok" : "is-err");
        if (res.ok) { lead.reset(); }
      }).catch(function () {
        msg.textContent = "Network error. Please try again.";
        msg.className = "micro is-err";
      }).then(function () { btn.disabled = false; });
    });
  }

  /* ------------------------------------------------------------ Scroll reveal */
  var reveals = $all(".reveal");
  if (!("IntersectionObserver" in window) || reduceMotion) {
    reveals.forEach(function (el) { el.classList.add("is-visible"); });
  } else {
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) { entry.target.classList.add("is-visible"); io.unobserve(entry.target); }
      });
    }, { rootMargin: "0px 0px -8% 0px", threshold: 0.08 });
    reveals.forEach(function (el) { io.observe(el); });
  }
})();
