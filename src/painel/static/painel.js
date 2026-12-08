// Painel de atendimento: atualização automática, "Enter envia" e som de mensagem nova.
// Sem dependências. Só insere HTML devolvido pelo próprio servidor (já escapado
// pelo Jinja2) — nunca monta HTML com texto vindo do cliente.
(function () {
  "use strict";

  var body = document.body;
  var lista = document.getElementById("lista");
  var timeline = document.getElementById("timeline");
  var conversa = body.dataset.conversa;
  var lastUnread = null;

  function params() {
    var p = new URLSearchParams();
    p.set("aba", body.dataset.aba || "open");
    if (body.dataset.q) p.set("q", body.dataset.q);
    if (body.dataset.naoLidas) p.set("nao_lidas", "true");
    if (conversa) p.set("c", conversa);
    return p.toString();
  }

  function fetchFragment(url) {
    return fetch(url, { credentials: "same-origin", headers: { "Accept": "text/html" } })
      .then(function (r) {
        if (r.status === 401) { window.location.href = "/login"; throw new Error("sessão expirada"); }
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.text();
      });
  }

  function beep() {
    try {
      var Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      var ctx = new Ctx(), osc = ctx.createOscillator(), gain = ctx.createGain();
      osc.frequency.value = 880; gain.gain.value = 0.08;
      osc.connect(gain); gain.connect(ctx.destination);
      osc.start(); osc.stop(ctx.currentTime + 0.15);
    } catch (e) { /* navegador sem áudio: segue sem som */ }
  }

  function refreshList() {
    if (!lista) return;
    fetchFragment("/partials/lista?" + params()).then(function (html) {
      lista.innerHTML = html;
      var ul = lista.querySelector("[data-unread-total]");
      var unread = ul ? parseInt(ul.dataset.unreadTotal, 10) || 0 : 0;
      if (lastUnread !== null && unread > lastUnread) beep();
      lastUnread = unread;
    }).catch(function () {});
  }

  function nearBottom(el) { return el.scrollHeight - el.scrollTop - el.clientHeight < 80; }

  function windowState() {
    var el = timeline && timeline.querySelector("[data-window-open]");
    return el ? el.dataset.windowOpen : null;
  }
  var initialWindow = windowState();

  function refreshTimeline() {
    if (!timeline || !conversa) return;
    var stick = nearBottom(timeline);
    fetchFragment("/partials/conversa/" + encodeURIComponent(conversa)).then(function (html) {
      timeline.innerHTML = html;
      if (stick) timeline.scrollTop = timeline.scrollHeight;
      // A janela de 24 h abriu ou fechou: recarrega para mostrar/esconder o campo
      // de resposta — mas nunca joga fora um texto que a atendente está escrevendo.
      var draft = document.querySelector("#composer textarea");
      if (windowState() !== initialWindow && !(draft && draft.value.trim())) window.location.reload();
    }).catch(function () {});
  }

  if (timeline) timeline.scrollTop = timeline.scrollHeight;
  var ul0 = lista && lista.querySelector("[data-unread-total]");
  lastUnread = ul0 ? parseInt(ul0.dataset.unreadTotal, 10) || 0 : 0;

  var composer = document.getElementById("composer");
  if (composer) {
    var textarea = composer.querySelector("textarea");
    textarea.focus();
    textarea.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) {
        ev.preventDefault();
        if (textarea.value.trim()) composer.requestSubmit();
      }
    });
    composer.addEventListener("submit", function () {
      var btn = composer.querySelector("button[type=submit]");
      if (btn) btn.disabled = true;            // evita envio duplo
    });
  }

  setInterval(refreshList, 5000);
  setInterval(refreshTimeline, 3000);
})();
