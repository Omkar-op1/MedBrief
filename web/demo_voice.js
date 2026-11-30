(() => {
  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  const languageTags = {en: "en-IN", hi: "hi-IN", mr: "mr-IN"};
  let activeRecognition = null;

  function stopRecognition(recognition, method) {
    try {
      recognition[method]();
    } catch (error) {
      if (error.name !== "InvalidStateError") {
        console.error("Could not stop browser speech recognition.", error);
      }
    }
  }

  function supportsRecognition() {
    return typeof Recognition === "function";
  }

  function canSpeak() {
    return "speechSynthesis" in window
      && typeof window.SpeechSynthesisUtterance === "function";
  }

  async function microphonePermission() {
    const permissions = window.navigator && window.navigator.permissions;
    if (!permissions || typeof permissions.query !== "function") return "unknown";
    try {
      const permission = await permissions.query({name: "microphone"});
      return permission.state;
    } catch (error) {
      console.warn("Could not check microphone permission; speech recognition will request access.", error);
      return "unknown";
    }
  }

  function waitForVoices() {
    const synthesis = window.speechSynthesis;
    if (typeof synthesis.getVoices !== "function" || synthesis.getVoices().length) {
      return Promise.resolve(true);
    }

    return new Promise(resolve => {
      let settled = false;
      let timeout;
      const finish = () => {
        if (settled) return;
        settled = true;
        clearTimeout(timeout);
        if (typeof synthesis.removeEventListener === "function") {
          synthesis.removeEventListener("voiceschanged", onVoicesChanged);
        }
        resolve(synthesis.getVoices().length > 0);
      };
      const onVoicesChanged = () => finish();
      if (typeof synthesis.addEventListener === "function") {
        synthesis.addEventListener("voiceschanged", onVoicesChanged);
      }
      timeout = setTimeout(finish, 1200);
    });
  }

  async function speak(text, language) {
    if (!canSpeak()) return Promise.resolve(false);
    const synthesis = window.speechSynthesis;
    if (!await waitForVoices()) return false;
    synthesis.cancel();
    return new Promise(resolve => {
      const utterance = new window.SpeechSynthesisUtterance(text);
      utterance.lang = languageTags[language] || languageTags.en;
      utterance.rate = 0.96;
      let settled = false;
      const finish = spoken => {
        if (settled) return;
        settled = true;
        clearTimeout(timeout);
        resolve(spoken);
      };
      const wordCount = text.trim().split(/\s+/).filter(Boolean).length;
      const timeout = setTimeout(() => {
        synthesis.cancel();
        finish(false);
      }, Math.min(30000, Math.max(6000, wordCount * 500)));
      utterance.onend = () => finish(true);
      utterance.onerror = () => finish(false);
      try {
        synthesis.speak(utterance);
      } catch (error) {
        console.error("Could not start browser speech output.", error);
        finish(false);
      }
    });
  }

  async function listenOnce(language, onInterim) {
    if (!supportsRecognition()) {
      return Promise.reject(new Error("speech-recognition-unsupported"));
    }
    const hostname = window.location.hostname;
    if (!window.isSecureContext
        && !["localhost", "127.0.0.1", "::1", "[::1]"].includes(hostname)) {
      const error = new Error("secure-context-required");
      error.code = "secure-context-required";
      return Promise.reject(error);
    }
    if (await microphonePermission() === "denied") {
      const error = new Error("not-allowed");
      error.code = "not-allowed";
      throw error;
    }

    return new Promise((resolve, reject) => {
      const recognition = new Recognition();
      let settled = false;
      let finalTranscript = "";
      let lastInterim = "";
      let listeningTimeout;
      const joinTranscripts = (...parts) => parts
        .filter(Boolean)
        .join(" ")
        .replace(/\s+/g, " ")
        .trim();
      const settle = (error, value) => {
        if (settled) return;
        settled = true;
        clearTimeout(listeningTimeout);
        if (activeRecognition === recognition) activeRecognition = null;
        recognition.onresult = null;
        recognition.onerror = null;
        recognition.onend = null;
        recognition.onstart = null;
        stopRecognition(recognition, error ? "abort" : "stop");
        if (error) reject(error);
        else resolve(value);
      };
      const resetListeningTimeout = () => {
        clearTimeout(listeningTimeout);
        listeningTimeout = setTimeout(() => {
          const answer = joinTranscripts(finalTranscript, lastInterim);
          if (answer) settle(null, answer);
          else settle(new Error("no-speech"));
        }, 30000);
      };

      recognition.lang = languageTags[language] || languageTags.en;
      recognition.continuous = false;
      recognition.interimResults = true;
      recognition.maxAlternatives = 1;
      recognition.onresult = event => {
        const interim = [];
        const final = [];
        for (let index = 0; index < event.results.length; index++) {
          const result = event.results[index];
          const transcript = result[0] && result[0].transcript;
          if (!transcript) continue;
          (result.isFinal ? final : interim).push(transcript);
        }
        finalTranscript = joinTranscripts(...final);
        lastInterim = joinTranscripts(...interim);
        if (onInterim) onInterim(joinTranscripts(finalTranscript, lastInterim));
        resetListeningTimeout();
      };
      recognition.onerror = event => {
        const answer = joinTranscripts(finalTranscript, lastInterim);
        if (event.error === "no-speech" && answer) {
          settle(null, answer);
          return;
        }
        const error = new Error(event.error || "speech-recognition-failed");
        error.code = event.error;
        settle(error);
      };
      recognition.onend = () => {
        const answer = joinTranscripts(finalTranscript, lastInterim);
        if (answer) settle(null, answer);
        else settle(new Error("no-speech"));
      };
      recognition.onstart = resetListeningTimeout;
      activeRecognition = recognition;

      try {
        resetListeningTimeout();
        recognition.start();
      } catch (error) {
        settle(error);
      }
    });
  }

  function cancel() {
    const recognition = activeRecognition;
    activeRecognition = null;
    if (recognition) {
      recognition.onresult = null;
      recognition.onerror = null;
      recognition.onend = null;
      stopRecognition(recognition, "abort");
    }
    if ("speechSynthesis" in window) window.speechSynthesis.cancel();
  }

  window.MedbriefDemoVoice = Object.freeze({
    supportsRecognition,
    canSpeak,
    microphonePermission,
    speak,
    listenOnce,
    cancel
  });
})();
