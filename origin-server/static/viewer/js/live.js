const statusUrl = new URL("/live/current", window.location.origin);
const video = document.getElementById("live-video");
const status = document.getElementById("live-status");
const retryButton = document.getElementById("retry-live");
const retryDelayMs = 5000;

let peerConnection = null;
let currentSession = null;
let whepSessionUrl = null;
let pollTimer = null;
let polling = false;

function closePeerConnection() {
  if (whepSessionUrl) {
    const endpoint = whepSessionUrl;
    whepSessionUrl = null;
    fetch(endpoint, { method: "DELETE", cache: "no-store", keepalive: true })
      .then((response) => {
        if (!response.ok) {
          console.warn(`WHEP session cleanup failed (${response.status}).`);
        }
      })
      .catch((error) => console.warn("WHEP session cleanup failed.", error));
  }
  if (peerConnection) {
    peerConnection.close();
    peerConnection = null;
  }
  currentSession = null;
  video.srcObject = null;
}

function schedulePoll() {
  window.clearTimeout(pollTimer);
  pollTimer = window.setTimeout(checkLiveStatus, retryDelayMs);
}

function waitForIceGathering(peer, timeoutMs = 15000) {
  if (peer.iceGatheringState === "complete") {
    return Promise.resolve();
  }

  return new Promise((resolve, reject) => {
    const cleanup = () => {
      window.clearTimeout(timeout);
      peer.removeEventListener("icegatheringstatechange", onStateChange);
    };
    const onStateChange = () => {
      if (peer.iceGatheringState === "complete") {
        cleanup();
        resolve();
      }
    };
    const timeout = window.setTimeout(() => {
      cleanup();
      reject(new Error("ICE candidate gathering timed out."));
    }, timeoutMs);

    peer.addEventListener("icegatheringstatechange", onStateChange);
  });
}

async function connectToWhep(whepUrl, iceServers) {
  const endpoint = new URL(whepUrl, window.location.origin);
  if (endpoint.origin !== window.location.origin) {
    throw new Error("Origin must return a same-origin WHEP URL under /live/ for Cloudflare Tunnel playback.");
  }

  const peer = new RTCPeerConnection({
    iceServers: Array.isArray(iceServers) ? iceServers : [],
  });
  peerConnection = peer;
  peer.addTransceiver("video", { direction: "recvonly" });
  peer.addTransceiver("audio", { direction: "recvonly" });

  peer.addEventListener("track", (event) => {
    if (peer !== peerConnection) {
      return;
    }
    video.srcObject = event.streams[0] || new MediaStream([event.track]);
    video.play().catch(() => {
      status.textContent = "Live stream ready. Press Play to watch.";
    });
  });

  peer.addEventListener("connectionstatechange", () => {
    if (peer !== peerConnection) {
      return;
    }
    if (peer.connectionState === "connected") {
      status.textContent = "Live stream connected";
    } else if (peer.connectionState === "failed") {
      status.textContent = "Live connection failed. Retrying…";
      closePeerConnection();
      schedulePoll();
    }
  });

  const offer = await peer.createOffer();
  await peer.setLocalDescription(offer);
  await waitForIceGathering(peer);

  const response = await fetch(endpoint.href, {
    method: "POST",
    headers: {
      Accept: "application/sdp",
      "Content-Type": "application/sdp",
    },
    body: peer.localDescription.sdp,
    cache: "no-store",
    redirect: "error",
  });
  if (!response.ok) {
    throw new Error(`Origin WHEP negotiation failed (${response.status}).`);
  }

  const location = response.headers.get("Location");
  if (location) {
    const sessionEndpoint = new URL(location, endpoint);
    if (sessionEndpoint.origin !== window.location.origin) {
      throw new Error("Origin returned a WHEP session URL outside the viewer's origin.");
    }
    whepSessionUrl = sessionEndpoint.href;
  }

  const answer = await response.text();
  await peer.setRemoteDescription({ type: "answer", sdp: answer });
}

async function checkLiveStatus() {
  if (polling) {
    return;
  }
  polling = true;
  retryButton.hidden = true;

  try {
    const response = await fetch(statusUrl, { cache: "no-store" });
    if (!response.ok) {
      throw new Error(`Origin live-status request failed (${response.status}).`);
    }

    const live = await response.json();
    if (!live.active) {
      closePeerConnection();
      status.textContent = "Waiting for Origin to start a live stream…";
      schedulePoll();
      return;
    }
    if (!live.whep_url) {
      closePeerConnection();
      status.textContent = "Origin is live but has not provided a WHEP URL yet.";
      schedulePoll();
      return;
    }

    const session = String(live.session || live.whep_url);
    if (peerConnection && currentSession === session) {
      schedulePoll();
      return;
    }

    closePeerConnection();
    status.textContent = "Connecting to Origin…";
    await connectToWhep(live.whep_url, live.ice_servers);
    if (peerConnection) {
      currentSession = session;
    }
    schedulePoll();
  } catch (error) {
    closePeerConnection();
    status.textContent = error instanceof Error ? error.message : "Could not connect to Origin.";
    retryButton.hidden = false;
    schedulePoll();
  } finally {
    polling = false;
  }
}

retryButton.addEventListener("click", () => {
  window.clearTimeout(pollTimer);
  checkLiveStatus();
});

window.addEventListener("pagehide", closePeerConnection);

checkLiveStatus();
