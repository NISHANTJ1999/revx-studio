// REVX Studio Interactive Production Console Client Script

document.addEventListener("DOMContentLoaded", () => {
    setupWorkspaceTabs();
    setupQuickRideChips();
    setupCharCounter();
    setupVoiceRecorder();
    setupSSDForm();
    setupCopyButtons();
    setupTimelinePlayerSync();
    setupPlanJsonDrawer();
    setupClipFilter();
    setupLightbox();
    setupDiscordAjax();
    setupLogViewer();
    setupLiveStatusPolling();
});

function showToast(message, kind = "ok") {
    const container = document.getElementById("toast-container");
    if (!container) return;
    const toast = document.createElement("div");
    toast.className = `toast toast-${kind}`;
    toast.textContent = message;
    container.appendChild(toast);
    setTimeout(() => {
        toast.remove();
    }, 3500);
}

function setupWorkspaceTabs() {
    const buttons = document.querySelectorAll(".tab-btn[data-tab]");
    const sections = document.querySelectorAll("[data-section]");
    if (!buttons.length) return;

    buttons.forEach((btn) => {
        btn.addEventListener("click", () => {
            const target = btn.dataset.tab || "all";
            buttons.forEach((b) => b.classList.toggle("active", b === btn));
            sections.forEach((sec) => {
                if (target === "all") {
                    sec.classList.remove("tab-hidden");
                } else {
                    const match = (sec.dataset.section || "") === target;
                    sec.classList.toggle("tab-hidden", !match);
                }
            });
            if (target === "system") {
                fetchAndRenderLogs();
            }
        });
    });
}

function setupQuickRideChips() {
    const textarea = document.getElementById("creative-note-input");
    if (!textarea) return;
    document.querySelectorAll(".tag-chip[data-tag]").forEach((chip) => {
        chip.addEventListener("click", () => {
            const tag = chip.dataset.tag || "";
            if (!tag) return;
            const current = textarea.value.trim();
            textarea.value = current ? `${current}; ${tag}` : tag;
            textarea.dispatchEvent(new Event("input"));
            textarea.focus();
            showToast(`Added tag: ${tag}`, "ok");
        });
    });
}

function setupCharCounter() {
    const textarea = document.getElementById("creative-note-input");
    const counter = document.getElementById("note-char-count");
    if (!textarea || !counter) return;
    const update = () => {
        counter.textContent = `${textarea.value.length} characters`;
    };
    textarea.addEventListener("input", update);
    update();
}

function setupVoiceRecorder() {
    const recordBtn = document.getElementById("btn-record-voice");
    const stopBtn = document.getElementById("btn-stop-voice");
    const statusEl = document.getElementById("recording-status");
    const timerEl = document.getElementById("recording-timer");
    const previewEl = document.getElementById("voice-preview");
    const fileInput = document.getElementById("voice-note-file");
    const canvas = document.getElementById("voice-waveform");

    if (!recordBtn || !stopBtn) return;

    let mediaRecorder = null;
    let chunks = [];
    let audioCtx = null;
    let analyser = null;
    let rafId = null;
    let timerId = null;
    let startedAt = 0;

    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        recordBtn.disabled = true;
        statusEl.textContent = "Microphone API unavailable in this browser; use audio file upload.";
        return;
    }

    const drawWaveform = () => {
        if (!canvas || !analyser) return;
        const ctx = canvas.getContext("2d");
        const buf = new Uint8Array(analyser.frequencyBinCount);
        const render = () => {
            analyser.getByteFrequencyData(buf);
            ctx.clearRect(0, 0, canvas.width, canvas.height);
            const barCount = 48;
            const step = Math.max(1, Math.floor(buf.length / barCount));
            const barW = canvas.width / barCount;
            for (let i = 0; i < barCount; i++) {
                const v = buf[i * step] / 255.0;
                const h = Math.max(4, v * (canvas.height - 6));
                ctx.fillStyle = v > 0.55 ? "#ff4d4d" : "#3b82f6";
                ctx.fillRect(i * barW + 2, (canvas.height - h) / 2, Math.max(2, barW - 4), h);
            }
            rafId = requestAnimationFrame(render);
        };
        render();
    };

    const cleanupVisuals = () => {
        if (rafId) cancelAnimationFrame(rafId);
        if (timerId) clearInterval(timerId);
        if (audioCtx) {
            audioCtx.close().catch(() => {});
            audioCtx = null;
        }
        if (canvas) canvas.classList.remove("active");
    };

    recordBtn.addEventListener("click", async () => {
        try {
            const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
            chunks = [];
            mediaRecorder = new MediaRecorder(stream);

            try {
                audioCtx = new (window.AudioContext || window.webkitAudioContext)();
                const source = audioCtx.createMediaStreamSource(stream);
                analyser = audioCtx.createAnalyser();
                analyser.fftSize = 128;
                source.connect(analyser);
                if (canvas) canvas.classList.add("active");
                drawWaveform();
            } catch (_) {
                // Visual waveform is optional enhancement
            }

            startedAt = Date.now();
            if (timerEl) {
                timerEl.style.display = "inline-block";
                timerEl.textContent = "00:00";
                timerId = setInterval(() => {
                    const sec = Math.floor((Date.now() - startedAt) / 1000);
                    const mm = String(Math.floor(sec / 60)).padStart(2, "0");
                    const ss = String(sec % 60).padStart(2, "0");
                    timerEl.textContent = `${mm}:${ss}`;
                }, 250);
            }

            mediaRecorder.ondataavailable = (e) => {
                if (e.data && e.data.size > 0) chunks.push(e.data);
            };

            mediaRecorder.onstop = () => {
                cleanupVisuals();
                const mimeType = mediaRecorder.mimeType || "audio/webm";
                const blob = new Blob(chunks, { type: mimeType });
                const ext = mimeType.includes("mp4") ? "m4a" : "webm";
                const file = new File([blob], `voice_note.${ext}`, { type: mimeType });

                const dt = new DataTransfer();
                dt.items.add(file);
                fileInput.files = dt.files;

                previewEl.src = URL.createObjectURL(blob);
                previewEl.style.display = "block";
                statusEl.textContent = `Recorded ${(blob.size / 1024).toFixed(1)} KB — ready to submit.`;
                stream.getTracks().forEach((t) => t.stop());
            };

            mediaRecorder.start();
            recordBtn.disabled = true;
            stopBtn.disabled = false;
            statusEl.textContent = "Recording live audio...";
        } catch (err) {
            cleanupVisuals();
            statusEl.textContent = `Microphone unavailable: ${err.message}`;
        }
    });

    stopBtn.addEventListener("click", () => {
        if (mediaRecorder && mediaRecorder.state !== "inactive") {
            mediaRecorder.stop();
            recordBtn.disabled = false;
            stopBtn.disabled = true;
        }
    });
}

function setupSSDForm() {
    const form = document.getElementById("ssd-setup-form");
    const input = document.getElementById("ssd-volume-path");
    const msgEl = document.getElementById("ssd-setup-msg");

    document.querySelectorAll(".volume-select-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
            if (input) input.value = btn.dataset.path || "";
        });
    });

    if (!form) return;
    form.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (!input || !input.value.trim()) return;

        msgEl.textContent = "Configuring SSD...";
        const formData = new FormData();
        formData.append("volume_path", input.value.trim());

        try {
            const resp = await fetch("/api/setup-ssd", { method: "POST", body: formData });
            const data = await resp.json();
            if (resp.ok && data.status === "ok") {
                msgEl.textContent = `Configured ${data.volume} (${data.free_gb.toFixed(1)} GB free). Reloading...`;
                showToast(`SSD ${data.volume} initialized`, "ok");
                setTimeout(() => window.location.reload(), 700);
            } else {
                msgEl.textContent = `Error: ${data.message || "Failed to configure SSD"}`;
                showToast(data.message || "SSD setup failed", "err");
            }
        } catch (err) {
            msgEl.textContent = `Request failed: ${err.message}`;
        }
    });
}

function setupCopyButtons() {
    document.querySelectorAll(".copy-btn[data-copy]").forEach((btn) => {
        btn.addEventListener("click", async () => {
            const text = btn.dataset.copy || "";
            if (!text) return;
            try {
                await navigator.clipboard.writeText(text);
                showToast("Copied path to clipboard", "ok");
            } catch (_) {
                showToast(text, "ok");
            }
        });
    });
}

function setupTimelinePlayerSync() {
    const track = document.getElementById("nle-timeline-track");
    if (!track) return;
    track.querySelectorAll(".nle-seg").forEach((seg) => {
        seg.addEventListener("click", () => {
            const clip = seg.dataset.clip || "";
            const tlStart = parseFloat(seg.dataset.tlStart || "0");
            const player = document.getElementById("preview-player");
            if (player) {
                player.currentTime = Math.max(0, tlStart);
                player.play().catch(() => {});
                player.scrollIntoView({ behavior: "smooth", block: "center" });
                showToast(`Seeked to ${clip} @ ${tlStart.toFixed(1)}s`, "ok");
            } else {
                showToast(`Segment ${clip} starts at ${tlStart.toFixed(1)}s (render preview to scrub)`, "ok");
            }
        });
    });
}

function setupPlanJsonDrawer() {
    const btn = document.getElementById("btn-toggle-plan-json");
    const drawer = document.getElementById("plan-json-drawer");
    if (!btn || !drawer) return;

    btn.addEventListener("click", async () => {
        if (drawer.style.display !== "none") {
            drawer.style.display = "none";
            btn.textContent = "Inspect JSON";
            return;
        }
        const dayId = btn.dataset.day;
        if (!drawer.textContent.trim()) {
            drawer.textContent = "Loading plan JSON...";
            try {
                const resp = await fetch(`/api/job/${dayId}/edit-plan`);
                const json = await resp.json();
                drawer.textContent = JSON.stringify(json, null, 2);
            } catch (err) {
                drawer.textContent = `Failed to load plan JSON: ${err.message}`;
            }
        }
        drawer.style.display = "block";
        btn.textContent = "Hide JSON";
    });
}

function setupClipFilter() {
    const input = document.getElementById("clip-search-input");
    const table = document.getElementById("manifest-table");
    if (!input || !table) return;

    input.addEventListener("input", () => {
        const q = input.value.trim().toLowerCase();
        table.querySelectorAll("tbody tr").forEach((row) => {
            const text = row.textContent.toLowerCase();
            row.style.display = !q || text.includes(q) ? "" : "none";
        });
    });
}

function setupLightbox() {
    const modal = document.getElementById("lightbox-modal");
    const imgEl = document.getElementById("lightbox-img");
    const titleEl = document.getElementById("lightbox-title");
    const closeBtn = document.getElementById("lightbox-close");
    const prevBtn = document.getElementById("lightbox-prev");
    const nextBtn = document.getElementById("lightbox-next");
    if (!modal || !imgEl) return;

    const triggers = Array.from(document.querySelectorAll(".lightbox-trigger"));
    if (!triggers.length) return;
    let activeIdx = 0;

    const showIndex = (idx) => {
        activeIdx = (idx + triggers.length) % triggers.length;
        const target = triggers[activeIdx];
        imgEl.src = target.getAttribute("src") || "";
        if (titleEl) titleEl.textContent = target.dataset.title || target.alt || "";
        modal.classList.add("open");
    };

    triggers.forEach((el, idx) => {
        el.addEventListener("click", () => showIndex(idx));
    });

    if (closeBtn) closeBtn.addEventListener("click", () => modal.classList.remove("open"));
    if (prevBtn) prevBtn.addEventListener("click", () => showIndex(activeIdx - 1));
    if (nextBtn) nextBtn.addEventListener("click", () => showIndex(activeIdx + 1));

    modal.addEventListener("click", (e) => {
        if (e.target === modal) modal.classList.remove("open");
    });

    document.addEventListener("keydown", (e) => {
        if (!modal.classList.contains("open")) return;
        if (e.key === "Escape") modal.classList.remove("open");
        if (e.key === "ArrowLeft") showIndex(activeIdx - 1);
        if (e.key === "ArrowRight") showIndex(activeIdx + 1);
    });
}

function setupDiscordAjax() {
    const testBtn = document.getElementById("btn-test-discord");
    if (testBtn) {
        testBtn.addEventListener("click", async () => {
            testBtn.disabled = true;
            testBtn.textContent = "Sending...";
            try {
                const resp = await fetch("/api/test-discord", { method: "POST" });
                const data = await resp.json();
                if (resp.ok && data.sent) {
                    showToast("Discord & Mac test alert sent cleanly!", "ok");
                } else {
                    showToast(data.message || "Failed to send Discord alert", "err");
                }
            } catch (err) {
                showToast(`Request error: ${err.message}`, "err");
            } finally {
                testBtn.disabled = false;
                testBtn.textContent = "Send Test Discord Alert";
            }
        });
    }
}

async function fetchAndRenderLogs() {
    const box = document.getElementById("live-log-box");
    if (!box) return;
    try {
        const resp = await fetch("/api/logs?lines=80");
        const data = await resp.json();
        box.textContent = (data.lines || []).join("\n") || "(No log entries yet)";
        box.scrollTop = box.scrollHeight;
    } catch (err) {
        box.textContent = `Could not fetch logs: ${err.message}`;
    }
}

function setupLogViewer() {
    const btn = document.getElementById("btn-load-logs");
    if (btn) {
        btn.addEventListener("click", async () => {
            await fetchAndRenderLogs();
            showToast("Logs refreshed", "ok");
        });
    }
}

function setupLiveStatusPolling() {
    const mainEl = document.querySelector("main");
    const toggleBtn = document.getElementById("btn-toggle-sync");
    const refreshBtn = document.getElementById("btn-refresh-now");
    const dotEl = document.getElementById("live-dot");
    const statusText = document.getElementById("live-status-text");

    let syncEnabled = true;

    if (refreshBtn) {
        refreshBtn.addEventListener("click", () => window.location.reload());
    }
    if (toggleBtn) {
        toggleBtn.addEventListener("click", () => {
            syncEnabled = !syncEnabled;
            toggleBtn.textContent = syncEnabled ? "Pause Sync" : "Resume Sync";
            if (dotEl) dotEl.classList.toggle("paused", !syncEnabled);
            if (statusText) statusText.textContent = syncEnabled ? "Live Sync" : "Sync Paused";
        });
    }

    const initialState = mainEl ? mainEl.dataset.currentState : "IDLE";

    setInterval(async () => {
        if (!syncEnabled) return;

        const noteEl = document.getElementById("creative-note-input");
        const stopBtn = document.getElementById("btn-stop-voice");
        const discordEl = document.getElementById("discord-webhook-input");
        const videoEl = document.getElementById("preview-player");
        const isTyping =
            (noteEl && (document.activeElement === noteEl || noteEl.value.trim().length > 0)) ||
            (discordEl && document.activeElement === discordEl && discordEl.value.trim().length > 0);
        const isRecording = stopBtn && !stopBtn.disabled;
        const isWatching = videoEl && !videoEl.paused;

        try {
            const resp = await fetch("/api/status");
            if (!resp.ok) return;
            const data = await resp.json();

            const now = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
            if (statusText && syncEnabled) statusText.textContent = `Live · ${now}`;

            const incEl = document.getElementById("incoming-count-val");
            if (incEl) incEl.textContent = String(data.incoming_files ?? 0);

            const stageEl = document.getElementById("production-stage-msg");
            if (stageEl && data.progress_msg) stageEl.textContent = data.progress_msg;

            const curJob = data.active_job || data.latest_job;
            const liveState = curJob ? curJob.state : "IDLE";
            if (liveState !== initialState && !isTyping && !isRecording && !isWatching) {
                window.location.reload();
            }
        } catch (_) {
            // Silent retry on next interval
        }
    }, 4000);
}
