/* Full-screen kiosk slideshow for Guest Ambient Mode.
 * - Guest photos are pulled from /api/media/* and dropped the instant a guest
 *   leaves (SSE snapshot + guest_removed).
 * - Falls back to FALLBACK_MEDIA_DIR when no guests share.
 * - Idle overlay shows the QR code so guests can join in one tap.
 * - Burn-in protection: whole stage pixel-shifts every 3 minutes.
 */
(function () {
  "use strict";

  var stage = document.getElementById("stage");
  var layerA = document.getElementById("layerA");
  var layerB = document.getElementById("layerB");
  var clockEl = document.getElementById("clock");
  var attribution = document.getElementById("attribution");
  var attributionText = document.getElementById("attributionText");
  var idleCorner = document.getElementById("idleCorner");
  var idleHero = document.getElementById("idleHero");
  var idleUrl = document.getElementById("idleUrl");
  var qrSmall = document.getElementById("qrSmall");

  var slideMs = 12000;
  var guests = [];
  var fallback = [];
  var queue = [];
  var activeLayer = layerA;
  var activeKey = null;
  var zoomFlip = false;
  var generation = 0;
  var slideTimer = null;
  var fastTimer = null;
  var failedKeys = {};

  // -- playlist ----------------------------------------------------------
  function buildQueue() {
    var items = [];
    var sawGuest = false;
    guests.forEach(function (guest) {
      (guest.items || []).forEach(function (photo) {
        sawGuest = true;
        items.push({
          key: "g:" + guest.id + ":" + photo.id,
          url: photo.url + "?w=1920",
          guestId: guest.id,
          attribution: "Shared by " + (guest.name || "Guest")
        });
      });
    });
    if (!sawGuest) {
      fallback.forEach(function (file) {
        items.push({
          key: "f:" + file.filename,
          url: file.url,
          guestId: null,
          attribution: ""
        });
      });
    }
    return items;
  }

  function itemByKey(key) {
    for (var i = 0; i < queue.length; i++) {
      if (queue[i].key === key) return queue[i];
    }
    return null;
  }

  function applyGuests(nextGuests, config) {
    if (config && config.slide_seconds) {
      slideMs = Math.max(4, Number(config.slide_seconds) || 12) * 1000;
    }
    guests = nextGuests || [];
    queue = buildQueue();
    failedKeys = {};

    if (queue.length === 0) {
      stopTimer();
      fadeOutAll();
      activeKey = null;
      updateOverlays();
      return;
    }

    if (activeKey && !itemByKey(activeKey)) {
      // The photo on screen belonged to a guest who just left: drop it now.
      activeKey = null;
      stopTimer();
      nextSlide(true);
    } else if (!activeKey) {
      nextSlide(false);
    } else {
      updateOverlays();
    }
  }

  // -- rendering ---------------------------------------------------------
  function updateOverlays() {
    var hasGuestMedia = guests.some(function (g) { return (g.items || []).length > 0; });
    var hasQueue = queue.length > 0;
    var isIdle = !hasGuestMedia;

    idleHero.hidden = hasQueue;
    idleCorner.hidden = !(hasQueue && isIdle);
    stage.classList.toggle("bare", !hasQueue);

    if (hasQueue && isIdle) {
      attribution.hidden = true;
    }
  }

  function stopTimer() {
    if (slideTimer) {
      window.clearTimeout(slideTimer);
      slideTimer = null;
    }
  }

  function scheduleNext() {
    stopTimer();
    slideTimer = window.setTimeout(function () { nextSlide(false); }, slideMs);
  }

  function fadeOutAll() {
    layerA.classList.remove("active");
    layerB.classList.remove("active");
    layerA.removeAttribute("src");
    layerB.removeAttribute("src");
    attribution.hidden = true;
  }

  function pickNext() {
    if (queue.length === 0) return null;
    for (var i = 0; i < queue.length; i++) {
      var candidate = queue[i];
      if (failedKeys[candidate.key]) continue;
      if (!activeKey) return candidate;
      var activeIndex = -1;
      for (var j = 0; j < queue.length; j++) {
        if (queue[j].key === activeKey) { activeIndex = j; break; }
      }
      if (activeIndex === -1) return candidate;
      var next = queue[(activeIndex + 1 + i) % queue.length];
      if (!failedKeys[next.key]) return next;
      if (i >= queue.length - 1) return null;
    }
    return null;
  }

  function retriggerKenBurns(layer) {
    zoomFlip = !zoomFlip;
    layer.classList.remove("kb-a", "kb-b");
    void layer.offsetWidth;
    layer.classList.add(zoomFlip ? "kb-a" : "kb-b");
  }

  function showItem(item, fast) {
    stopTimer();
    generation += 1;
    var gen = generation;
    var next = activeLayer === layerA ? layerB : layerA;
    var prev = activeLayer;

    attributionText.textContent = item.attribution || "";
    attribution.hidden = !item.attribution;

    next.onload = null;
    next.onerror = null;
    next.classList.remove("active", "kb-a", "kb-b");
    next.alt = "";
    void next.offsetWidth;
    next.src = item.url;

    next.onload = function () {
      if (gen !== generation) return;
      if (fast) stage.classList.add("fast");
      retriggerKenBurns(next);
      next.classList.add("active");
      if (prev && prev !== next) prev.classList.remove("active");
      activeLayer = next;
      activeKey = item.key;
      if (fast) {
        window.clearTimeout(fastTimer);
        fastTimer = window.setTimeout(function () { stage.classList.remove("fast"); }, 500);
      }
      updateOverlays();
      scheduleNext();
    };

    next.onerror = function () {
      if (gen !== generation) return;
      failedKeys[item.key] = true;
      if (item.guestId) {
        // A dead guest image must not linger; try the next slide quickly.
        window.setTimeout(function () { nextSlide(false); }, 120);
      } else {
        window.setTimeout(function () { nextSlide(false); }, 120);
      }
    };

  }

  function nextSlide(fast) {
    generation += 1;
    var item = pickNext();
    if (!item) {
      if (queue.length > 0) {
        // All current items failed to load; fall back after a beat.
        stopTimer();
        failedKeys = {};
        window.setTimeout(function () {
          if (queue.length === 0) return;
          var retry = queue[0];
          showItem(retry, true);
        }, 2500);
      } else {
        fadeOutAll();
        activeKey = null;
        updateOverlays();
      }
      return;
    }
    if (item.key === activeKey) {
      // Single-slide playlist: restart the motion without reloading the image.
      retriggerKenBurns(activeLayer);
      scheduleNext();
      return;
    }
    showItem(item, !!fast);
  }

  // -- clock + burn-in protection ---------------------------------------
  function tickClock() {
    var now = new Date();
    var hh = String(now.getHours()).padStart(2, "0");
    var mm = String(now.getMinutes()).padStart(2, "0");
    clockEl.textContent = hh + ":" + mm;
  }

  var shifts = [[0, 0], [5, 3], [-4, 6], [6, -5], [-6, -2], [2, -6]];
  var shiftIndex = 0;
  function pixelShift() {
    shiftIndex = (shiftIndex + 1) % shifts.length;
    var s = shifts[shiftIndex];
    stage.style.transform = "translate(" + s[0] + "px, " + s[1] + "px)";
  }

  // -- server feed -------------------------------------------------------
  function connectEvents() {
    if (!window.EventSource) return;
    var es = new EventSource("/api/events");
    es.onmessage = function (event) {
      var message;
      try { message = JSON.parse(event.data); } catch (e) { return; }
      if (message.type === "snapshot") {
        applyGuests(message.guests || [], message.config || {});
      } else if (message.type === "guest_removed") {
        var remaining = guests.filter(function (g) { return g.id !== message.guest_id; });
        applyGuests(remaining, {});
      }
    };
  }

  function boot() {
    tickClock();
    window.setInterval(tickClock, 1000);
    window.setInterval(pixelShift, 180000);
    idleUrl.textContent = window.location.host;

    fetch("/api/tv/bootstrap", { credentials: "same-origin" })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        fallback = data.fallback || [];
        applyGuests(data.guests || [], data.config || {});
        if (data.config && data.config.public_base_url) {
          idleUrl.textContent = data.config.public_base_url.replace(/^https?:\/\//, "");
        }
      })
      .catch(function () {
        updateOverlays();
      })
      .then(function () {
        connectEvents();
      });
  }

  boot();
})();
