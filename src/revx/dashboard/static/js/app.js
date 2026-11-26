// REVX Studio Dashboard Client Script
// Handles in-browser voice note recording (MediaRecorder API),
// SSD volume setup form submission, and gentle status refresh.

document.addEventListener("DOMContentLoaded", () => {
    setupVoiceRecorder();
    setupSSDForm();
    setupAutoRefresh();
});

function setupVoiceRecorder() {
    const recordBtn = document.getElementById("btn-record-voice");
    const stopBtn = document.getElementById("btn-stop-voice");
    const statusEl = document.getElementById("recording-status");
    const previewEl = document.getElementById("voice-preview");
    const fileInput = document.getElementById("voice-note-file");

    if (!recordBtn || !stopBtn) return;

    let mediaRecorder = null;
    let chunks = [];

    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        recordBtn.disabled = true;
        statusEl.textContent = "Microphone API unavailable in this browser; use audio file upload.";
        return;
    }

    recordBtn.addEventListener("click", async () => {
        try {
            const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
            chunks = [];
            mediaRecorder = new MediaRecorder(stream);

            mediaRecorder.ondataavailable = (e) => {
                if (e.data && e.data.size > 0) chunks.push(e.data);
            };

            mediaRecorder.onstop = () => {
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
            statusEl.textContent = "Recording... click Stop when finished.";
        } catch (err) {
            statusEl.textContent = `Microphone permission denied or unavailable: ${err.message}`;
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
                setTimeout(() => window.location.reload(), 800);
            } else {
                msgEl.textContent = `Error: ${data.message || "Failed to configure SSD"}`;
            }
        } catch (err) {
            msgEl.textContent = `Request failed: ${err.message}`;
        }
    });
}

function setupAutoRefresh() {
    // Do not auto-reload while the user is typing a note or recording
    setInterval(() => {
        const noteEl = document.getElementById("creative-note-input");
        const stopBtn = document.getElementById("btn-stop-voice");
        const isTyping = noteEl && (document.activeElement === noteEl || noteEl.value.trim().length > 0);
        const isRecording = stopBtn && !stopBtn.disabled;
        if (!isTyping && !isRecording) {
            window.location.reload();
        }
    }, 15000);
}
