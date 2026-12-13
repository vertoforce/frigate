import { baseUrl } from "@/api/baseUrl";
import { useEffect, useMemo } from "react";

type MicPublisherProps = {
  streamName: string;
};

/**
 * Audio-only, send-only WebRTC session to go2rtc for two-way talk.
 *
 * Opens the browser microphone and publishes it to the stream's backchannel
 * while the video keeps playing in whatever player is already active (MSE,
 * jsmpeg). Renders nothing. Unmounting closes the session and stops the mic.
 */
export default function MicPublisher({ streamName }: MicPublisherProps) {
  const wsURL = useMemo(() => {
    return `${baseUrl.replace(/^http/, "ws")}live/webrtc/api/ws?src=${streamName}`;
  }, [streamName]);

  useEffect(() => {
    let closed = false;
    let pc: RTCPeerConnection | undefined;
    let ws: WebSocket | undefined;
    let tracks: MediaStreamTrack[] = [];

    const stop = () => {
      closed = true;
      if (ws) {
        ws.close();
        ws = undefined;
      }
      if (pc) {
        pc.close();
        pc = undefined;
      }
      tracks.forEach((t) => t.stop());
      tracks = [];
    };

    (async () => {
      let stream: MediaStream;
      try {
        stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      } catch (e) {
        // eslint-disable-next-line no-console
        console.error(`${streamName} - microphone unavailable: ${e}`);
        return;
      }
      if (closed) {
        stream.getTracks().forEach((t) => t.stop());
        return;
      }
      tracks = stream.getAudioTracks();

      pc = new RTCPeerConnection({
        bundlePolicy: "max-bundle",
        iceServers: [{ urls: "stun:stun.l.google.com:19302" }],
      });
      tracks.forEach((track) => {
        pc?.addTransceiver(track, { direction: "sendonly" });
      });

      ws = new WebSocket(wsURL);
      const sock = ws;
      const conn = pc;

      sock.addEventListener("open", () => {
        conn.addEventListener("icecandidate", (ev) => {
          if (!ev.candidate || sock.readyState !== WebSocket.OPEN) return;
          sock.send(
            JSON.stringify({
              type: "webrtc/candidate",
              value: ev.candidate.candidate,
            }),
          );
        });

        conn
          .createOffer()
          .then((offer) => conn.setLocalDescription(offer))
          .then(() => {
            if (sock.readyState !== WebSocket.OPEN) return;
            sock.send(
              JSON.stringify({
                type: "webrtc/offer",
                value: conn.localDescription?.sdp,
              }),
            );
          });
      });

      sock.addEventListener("message", (ev) => {
        const msg = JSON.parse(ev.data);
        if (msg.type === "webrtc/candidate") {
          conn.addIceCandidate({ candidate: msg.value, sdpMid: "0" });
        } else if (msg.type === "webrtc/answer") {
          conn.setRemoteDescription({ type: "answer", sdp: msg.value });
        } else if (msg.type === "error") {
          // eslint-disable-next-line no-console
          console.error(`${streamName} - two-way talk error: ${msg.value}`);
        }
      });
    })();

    return stop;
  }, [wsURL, streamName]);

  return null;
}
