"use strict";

const form = document.getElementById("fetch-form");
const urlInput = document.getElementById("url-input");
const fetchBtn = document.getElementById("fetch-btn");
const loadingBox = document.getElementById("loading");
const loadingText = document.getElementById("loading-text");
const errorBox = document.getElementById("error-box");
const resultSection = document.getElementById("result-section");
const previewThumb = document.getElementById("preview-thumb");
const previewSource = document.getElementById("preview-source");
const previewTitle = document.getElementById("preview-title");
const previewDuration = document.getElementById("preview-duration");
const optionsList = document.getElementById("options-list");

let currentVideoUrl = "";
let downloadMode = "prepare";
let isBusy = false;

function setLoading(visible, message) {
  if (visible) {
    loadingText.textContent = message || "Retrieving video information...";
    loadingBox.hidden = false;
  } else {
    loadingBox.hidden = true;
  }
}

function showError(message) {
  errorBox.textContent = message;
  errorBox.hidden = false;
}

function clearError() {
  errorBox.textContent = "";
  errorBox.hidden = true;
}

function formatDuration(seconds) {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds <= 0) {
    return "";
  }
  const hrs = Math.floor(seconds / 3600);
  const mins = Math.floor((seconds % 3600) / 60);
  const secs = Math.floor(seconds % 60);
  const pad = (n) => String(n).padStart(2, "0");
  if (hrs > 0) {
    return `${hrs}:${pad(mins)}:${pad(secs)}`;
  }
  return `${mins}:${pad(secs)}`;
}

function formatFileSize(bytes) {
  if (typeof bytes !== "number" || !Number.isFinite(bytes) || bytes <= 0) {
    return "";
  }
  const mb = bytes / (1024 * 1024);
  if (mb >= 1024) {
    return `${(mb / 1024).toFixed(2)} GB`;
  }
  if (mb >= 1) {
    return `${mb.toFixed(1)} MB`;
  }
  return `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

function setOptionButtonsDisabled(disabled) {
  const buttons = optionsList.querySelectorAll("button.download-btn");
  buttons.forEach((btn) => {
    btn.disabled = disabled;
  });
}

async function handleDownload(optionKey, optionLabel, buttonEl) {
  if (isBusy || !currentVideoUrl) {
    return;
  }
  isBusy = true;
  clearError();
  fetchBtn.disabled = true;
  setOptionButtonsDisabled(true);
  const originalBtnText = buttonEl.textContent;
  buttonEl.textContent = "Preparing...";
  setLoading(true, `Preparing ${optionLabel} MP4 download...`);

  try {
    if (downloadMode === "stream") {
      const params = new URLSearchParams({ url: currentVideoUrl, option: optionKey });
      const link = document.createElement("a");
      link.href = `/api/download?${params.toString()}`;
      link.download = "";
      document.body.appendChild(link);
      link.click();
      link.remove();
      return;
    }

    const response = await fetch("/api/prepare", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url: currentVideoUrl, option: optionKey }),
    });

    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(data.error || data.detail || "Failed to prepare MP4 download.");
    }

    const link = document.createElement("a");
    link.href = data.file_url;
    link.download = data.filename || "video.mp4";
    document.body.appendChild(link);
    link.click();
    link.remove();
  } catch (err) {
    showError(err.message || "Download failed. Please try again.");
  } finally {
    buttonEl.textContent = originalBtnText;
    setLoading(false);
    fetchBtn.disabled = false;
    setOptionButtonsDisabled(false);
    isBusy = false;
  }
}

function renderResult(data) {
  currentVideoUrl = data.url;
  downloadMode = data.download_mode || "prepare";
  previewSource.textContent = data.source_label || "Video";
  previewTitle.textContent = data.title || "Untitled Video";

  const durationText = formatDuration(data.duration);
  if (durationText) {
    previewDuration.textContent = `Duration: ${durationText}`;
    previewDuration.hidden = false;
  } else {
    previewDuration.textContent = "";
    previewDuration.hidden = true;
  }

  if (data.thumbnail) {
    previewThumb.onload = () => {
      previewThumb.hidden = false;
    };
    previewThumb.onerror = () => {
      previewThumb.hidden = true;
      previewThumb.removeAttribute("src");
    };
    previewThumb.src = data.thumbnail;
  } else {
    previewThumb.hidden = true;
    previewThumb.removeAttribute("src");
  }

  optionsList.innerHTML = "";
  const options = Array.isArray(data.options) ? data.options : [];

  if (options.length === 0) {
    showError("No MP4 download options are available for this video.");
    resultSection.hidden = true;
    return;
  }

  options.forEach((opt) => {
    const row = document.createElement("div");
    row.className = "option-row";

    const info = document.createElement("div");
    info.className = "option-info";

    const label = document.createElement("span");
    label.className = "option-label";
    label.textContent = opt.label;

    const meta = document.createElement("span");
    meta.className = "option-meta";
    const sizeText = formatFileSize(opt.filesize);
    meta.textContent = sizeText ? `MP4 · ~${sizeText}` : "MP4";

    info.appendChild(label);
    info.appendChild(meta);

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "download-btn";
    btn.textContent = "Download MP4";
    btn.addEventListener("click", () => handleDownload(opt.key, opt.label, btn));

    row.appendChild(info);
    row.appendChild(btn);
    optionsList.appendChild(row);
  });

  resultSection.hidden = false;
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (isBusy) {
    return;
  }

  const rawUrl = urlInput.value.trim();
  clearError();
  resultSection.hidden = true;

  if (!rawUrl) {
    showError("Please paste a video URL first.");
    urlInput.focus();
    return;
  }

  isBusy = true;
  fetchBtn.disabled = true;
  setLoading(true, "Retrieving video information...");

  try {
    const response = await fetch("/api/fetch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url: rawUrl }),
    });

    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(data.error || data.detail || "Unable to retrieve video information.");
    }

    renderResult(data);
  } catch (err) {
    showError(err.message || "An error occurred while fetching the video.");
  } finally {
    setLoading(false);
    fetchBtn.disabled = false;
    isBusy = false;
  }
});
