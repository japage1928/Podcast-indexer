/* Progressive enhancement only. Every action here has a server-rendered
   fallback; JS makes save/follow/dismiss feel instant. */

(function () {
  "use strict";

  function post(url, body) {
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
      credentials: "same-origin"
    }).then(function (r) {
      if (r.status === 401) {
        window.location.href = "/login?next=" + encodeURIComponent(window.location.pathname);
        return null;
      }
      return r.json();
    });
  }

  // Save / follow toggles.
  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-toggle]");
    if (!button) return;
    event.preventDefault();

    var kind = button.dataset.toggle;              // save | follow
    var on = button.dataset.on === "1";
    var payload = { remove: on };
    if (button.dataset.podcastId) payload.podcast_id = parseInt(button.dataset.podcastId, 10);
    if (button.dataset.episodeId) payload.episode_id = parseInt(button.dataset.episodeId, 10);

    button.disabled = true;
    post("/api/" + kind, payload).then(function (data) {
      button.disabled = false;
      if (!data || !data.ok) return;
      var active = kind === "follow" ? data.following : data.saved;
      button.dataset.on = active ? "1" : "0";
      button.classList.toggle("on", active);
      var label = button.querySelector("[data-label]") || button;
      label.textContent = button.dataset[active ? "labelOn" : "labelOff"] || label.textContent;
    }).catch(function () { button.disabled = false; });
  });

  // "Not interested" on a recommendation card.
  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-dismiss]");
    if (!button) return;
    event.preventDefault();
    event.stopPropagation();

    var card = button.closest(".pcard");
    post("/api/feedback", {
      action: button.dataset.dismiss,
      podcast_id: parseInt(button.dataset.podcastId, 10)
    }).then(function (data) {
      if (data && data.ok && card) card.remove();
    });
  });

  // Search click-through, for ranking quality measurement.
  document.addEventListener("click", function (event) {
    var link = event.target.closest("[data-track-click]");
    if (!link) return;
    var payload = {
      query: link.dataset.query || "",
      position: parseInt(link.dataset.position || "0", 10)
    };
    if (link.dataset.podcastId) payload.podcast_id = parseInt(link.dataset.podcastId, 10);
    if (link.dataset.episodeId) payload.episode_id = parseInt(link.dataset.episodeId, 10);
    // keepalive so the beacon survives the navigation.
    fetch("/track/search-click", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      credentials: "same-origin",
      keepalive: true
    }).catch(function () {});
  });

  // Filter panel auto-submits so results stay one interaction away.
  var filterForm = document.querySelector("[data-autosubmit]");
  if (filterForm) {
    filterForm.addEventListener("change", function (event) {
      if (event.target.matches("select, input[type=checkbox]")) filterForm.submit();
    });
  }

  // Interest picker: toggle chips without a page round-trip.
  document.querySelectorAll("[data-chip-toggle]").forEach(function (chip) {
    chip.addEventListener("click", function () {
      var input = document.getElementById(chip.dataset.chipToggle);
      if (!input) return;
      input.checked = !input.checked;
      chip.classList.toggle("on", input.checked);
      chip.setAttribute("aria-pressed", input.checked ? "true" : "false");
    });
  });
})();
