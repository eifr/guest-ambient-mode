/* Guest onboarding flow for Guest Ambient Mode. */
(function () {
  "use strict";

  var state = null;
  var pollTimer = null;
  var nameTimer = null;
  var uploading = false;

  var views = {
    idle: document.getElementById("view-idle"),
    uploading: document.getElementById("view-uploading"),
    picker: document.getElementById("view-picker"),
    sharing: document.getElementById("view-sharing"),
    empty: document.getElementById("view-empty")
  };
  var nameInput = document.getElementById("nameInput");
  var errorText = document.getElementById("errorText");
  var headerState = document.getElementById("headerState");
  var photoInput = document.getElementById("photoInput");
  var uploadNote = document.getElementById("uploadNote");

  var LOCAL_BUTTONS = ["pickLocalBtn", "addLocalBtn", "retryLocalBtn"];
  var GOOGLE_BUTTONS = ["startBtn", "addMoreBtn", "retryBtn"];
  var ALL_BUTTONS = LOCAL_BUTTONS.concat(GOOGLE_BUTTONS, ["leaveBtn", "leaveBtn2", "openPickerBtn", "restartPickerBtn"]);

  function show(view) {
    Object.keys(views).forEach(function (key) {
      views[key].hidden = key !== view;
    });
  }

  function setError(message) {
    if (!message) {
      errorText.hidden = true;
      errorText.textContent = "";
      return;
    }
    errorText.hidden = false;
    errorText.textContent = message;
  }

  function api(path, options) {
    var opts = options || {};
    opts.credentials = "same-origin";
    opts.headers = Object.assign({ "Accept": "application/json" }, opts.headers || {});
    if (opts.body && typeof opts.body !== "string") {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(opts.body);
    }
    return fetch(path, opts).then(function (resp) {
      return resp.json().catch(function () { return {}; }).then(function (data) {
        if (!resp.ok) {
          var err = new Error(data.error || ("Request failed (" + resp.status + ")"));
          err.status = resp.status;
          throw err;
        }
        return data;
      });
    });
  }

  function firstName() {
    return (nameInput.value || "").trim();
  }

  function formatLimit(bytes) {
    if (!bytes) return "";
    if (bytes >= 1024 * 1024) return Math.round(bytes / (1024 * 1024)) + " MB";
    if (bytes >= 1024) return Math.round(bytes / 1024) + " KB";
    return bytes + " bytes";
  }

  function applyCapabilities() {
    var uploads = !state || state.upload_enabled !== false;
    var google = !state || state.oauth_configured !== false;
    LOCAL_BUTTONS.forEach(function (id) {
      var el = document.getElementById(id);
      if (el) el.hidden = !uploads;
    });
    GOOGLE_BUTTONS.forEach(function (id) {
      var el = document.getElementById(id);
      if (el) el.hidden = !google;
    });
    if (uploadNote) {
      if (!uploads) {
        uploadNote.textContent = "Direct photo uploads are disabled on this TV.";
      } else {
        var maxItems = state && state.upload_max_items ? state.upload_max_items : 0;
        var maxFile = state && state.upload_max_file_bytes ? formatLimit(state.upload_max_file_bytes) : "";
        uploadNote.textContent = maxItems
          ? "Pick photos from your camera roll. No sign-in needed." +
            (maxFile ? " Up to " + maxItems + " photos, " + maxFile + " each." : "")
          : "Pick photos from your camera roll. No sign-in needed.";
      }
    }
  }

  function setBusy(disabled) {
    ALL_BUTTONS.forEach(function (id) {
      var el = document.getElementById(id);
      if (el) el.disabled = disabled;
    });
  }

  function renderThumbs(items) {
    var list = document.getElementById("photoList");
    list.textContent = "";
    var limit = Math.min(items.length, 8);
    for (var i = 0; i < limit; i++) {
      var li = document.createElement("li");
      var img = document.createElement("img");
      img.loading = "lazy";
      img.alt = items[i].filename || "Photo";
      img.src = items[i].url + "?w=160";
      li.appendChild(img);
      list.appendChild(li);
    }
    if (items.length > limit) {
      var more = document.createElement("li");
      more.textContent = "+" + (items.length - limit);
      list.appendChild(more);
    }
  }

  function render(next) {
    state = next || { status: "none" };
    setError("");
    stopPolling();

    if (state.status === "sharing") {
      var count = state.item_count || 0;
      document.getElementById("sharingStatus").textContent =
        "Sharing " + count + (count === 1 ? " photo" : " photos") + " to the TV";
      document.getElementById("sharingOwner").textContent = "Shared by " + (state.display_name || "Guest");
      renderThumbs(state.items || []);
      headerState.hidden = false;
      applyCapabilities();
      show("sharing");
      return;
    }

    headerState.hidden = true;

    if (state.status === "empty") {
      applyCapabilities();
      show("empty");
      return;
    }

    if (state.status === "awaiting_picker" || state.status === "waiting_selection") {
      document.getElementById("pickerStatus").textContent =
        state.status === "waiting_selection" ? "Waiting for you to finish picking" : "Waiting for you to open the picker";
      applyCapabilities();
      show("picker");
      startPolling();
      return;
    }

    // none / pending
    nameInput.value = state.display_name && state.display_name !== "Guest" ? state.display_name : nameInput.value;
    applyCapabilities();
    show("idle");
  }

  function stopPolling() {
    if (pollTimer) {
      window.clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function startPolling() {
    stopPolling();
    pollTimer = window.setInterval(refresh, 3000);
  }

  function refresh() {
    if (uploading) return Promise.resolve(state);
    return api("/api/session").then(function (data) {
      if (!state || data.status !== state.status || data.item_count !== state.item_count) {
        render(data);
      } else {
        state = data;
      }
      return data;
    }).catch(function () { return state; });
  }

  function beginSession() {
    setError("");
    var btn = document.getElementById("startBtn");
    btn.disabled = true;
    api("/api/session", { method: "POST", body: { display_name: firstName() } }).then(function (data) {
      btn.disabled = false;
      if (data.status === "sharing") {
        render(data);
        return;
      }
      if (data.auth_url) {
        if (!data.oauth_configured) {
          setError("Google sign-in isn't configured on this TV yet.");
          return;
        }
        window.location.href = data.auth_url;
        return;
      }
      if (data.picker_url) {
        window.location.href = data.picker_url;
        return;
      }
      render(data);
    }).catch(function (err) {
      btn.disabled = false;
      setError("Couldn't start sharing. " + err.message);
    });
  }

  // -- local photo picker: pick from the phone's own gallery ----------------
  function pickLocal() {
    if (uploading) return;
    setError("");
    photoInput.click();
  }

  function onFilesSelected() {
    var files = Array.prototype.slice.call(photoInput.files || []);
    photoInput.value = "";
    if (!files.length || uploading) return;
    uploadFiles(files);
  }

  async function uploadOne(file, index, total) {
    var statusEl = document.getElementById("uploadStatus");
    statusEl.textContent = total === 1
      ? "Adding photo…"
      : "Adding photo " + (index + 1) + " of " + total + "…";
    var resp = await fetch(
      "/api/session/upload?filename=" + encodeURIComponent(file.name || "photo.jpg"),
      {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Accept": "application/json",
          "Content-Type": file.type || "application/octet-stream"
        },
        body: file
      }
    );
    var data = await resp.json().catch(function () { return {}; });
    if (!resp.ok) {
      throw new Error(data.error || ("Couldn't add that photo (" + resp.status + ")"));
    }
    return data;
  }

  async function uploadFiles(files) {
    uploading = true;
    stopPolling();
    setBusy(true);
    applyCapabilities();
    show("uploading");
    document.getElementById("uploadStatus").textContent =
      files.length === 1 ? "Adding photo…" : "Adding 1 of " + files.length + "…";

    var added = 0;
    var firstError = null;
    try {
      if (!state || state.status === "none" || !state.guest_id) {
        state = await api("/api/session", { method: "POST", body: { display_name: firstName() } });
      }
      for (var i = 0; i < files.length; i++) {
        try {
          state = await uploadOne(files[i], i, files.length);
          added += 1;
        } catch (err) {
          if (!firstError) firstError = err.message || "Couldn't add that photo.";
        }
      }
      var fresh = await api("/api/session").catch(function () { return state; });
      uploading = false;
      setBusy(false);
      render(fresh || { status: "none" });
      if (firstError) {
        setError((added > 0 ? "Some photos weren't added: " : "") + firstError);
      }
    } catch (err) {
      uploading = false;
      setBusy(false);
      render(state || { status: "none" });
      setError("Couldn't add photos. " + (err.message || "Please try again."));
    }
  }

  function openPickerAgain() {
    setError("");
    var btn = document.getElementById("addMoreBtn");
    if (btn) btn.disabled = true;
    api("/api/session/picker", { method: "POST", body: {} }).then(function (data) {
      if (btn) btn.disabled = false;
      if (data.picker_uri) {
        window.location.href = data.picker_uri;
      } else if (data.auth_url) {
        window.location.href = data.auth_url;
      }
    }).catch(function (err) {
      if (btn) btn.disabled = false;
      setError("Couldn't open Google Photos. " + err.message);
    });
  }

  function leave() {
    leaveButtons(true);
    api("/api/session/leave", { method: "POST", body: {} }).then(function () {
      leaveButtons(false);
      document.getElementById("photoList").textContent = "";
      nameInput.value = "";
      photoInput.value = "";
      render({ status: "none" });
    }).catch(function (err) {
      leaveButtons(false);
      setError("Couldn't stop sharing. " + err.message);
    });
  }

  function leaveButtons(disabled) {
    ["leaveBtn", "leaveBtn2"].forEach(function (id) {
      var el = document.getElementById(id);
      if (el) el.disabled = disabled;
    });
  }

  function saveName() {
    if (!state || state.status === "none") return;
    api("/api/session", { method: "PATCH", body: { display_name: firstName() } }).then(function (data) {
      state = data;
      if (data.status === "sharing") {
        document.getElementById("sharingOwner").textContent = "Shared by " + (data.display_name || "Guest");
      }
    }).catch(function () { /* best effort */ });
  }

  nameInput.addEventListener("input", function () {
    window.clearTimeout(nameTimer);
    nameTimer = window.setTimeout(saveName, 500);
  });

  photoInput.addEventListener("change", onFilesSelected);
  document.getElementById("pickLocalBtn").addEventListener("click", pickLocal);
  document.getElementById("addLocalBtn").addEventListener("click", pickLocal);
  document.getElementById("retryLocalBtn").addEventListener("click", pickLocal);

  document.getElementById("startBtn").addEventListener("click", beginSession);
  document.getElementById("openPickerBtn").addEventListener("click", function () {
    if (state && state.picker_url) {
      // New tab keeps this portal page polling, so the guest sees the result on return.
      var win = null;
      try { win = window.open(state.picker_url, "_blank"); } catch (e) { win = null; }
      if (!win) window.location.href = state.picker_url;
    } else {
      openPickerAgain();
    }
  });
  document.getElementById("restartPickerBtn").addEventListener("click", openPickerAgain);
  document.getElementById("addMoreBtn").addEventListener("click", openPickerAgain);
  document.getElementById("retryBtn").addEventListener("click", openPickerAgain);
  document.getElementById("leaveBtn").addEventListener("click", leave);
  document.getElementById("leaveBtn2").addEventListener("click", leave);

  // A guest returning from the picker tab gets a fresh look immediately.
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) refresh();
  });

  api("/api/session").then(render).catch(function () { render({ status: "none" }); });
})();
