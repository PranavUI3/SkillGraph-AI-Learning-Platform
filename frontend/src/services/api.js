import axios from "axios";

const api = axios.create({
  baseURL: "/api",
  headers: {
    "Content-Type": "application/json",
  },
});

// Intercept requests to inject bearer token if available
api.interceptors.request.use(
  (config) => {
    const token = localStorage.getItem("skillgraph_token");
    if (token) {
      config.headers.Authorization = `Bearer ${token}`;
    }
    return config;
  },
  (error) => Promise.reject(error),
);

// Intercept responses to handle 401 Unauthorized
api.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error.response && error.response.status === 401) {
      // Clear token if expired or invalid
      localStorage.removeItem("skillgraph_token");
      localStorage.removeItem("skillgraph_user");
      if (
        window.location.pathname !== "/login" &&
        window.location.pathname !== "/register" &&
        window.location.pathname !== "/"
      ) {
        window.location.href = "/login";
      }
    }
    return Promise.reject(error);
  },
);

export async function streamTutorChat(
  payload,
  { onMeta, onToken, onDone, onError, signal } = {},
) {
  const token = localStorage.getItem("skillgraph_token");
  const headers = {
    "Content-Type": "application/json",
  };
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }

  const response = await fetch("/api/tutor/chat/stream", {
    method: "POST",
    headers,
    body: JSON.stringify(payload),
    signal,
  });

  if (response.status === 401) {
    localStorage.removeItem("skillgraph_token");
    localStorage.removeItem("skillgraph_user");
    if (
      window.location.pathname !== "/login" &&
      window.location.pathname !== "/register" &&
      window.location.pathname !== "/"
    ) {
      window.location.href = "/login";
    }
    throw new Error("Session expired. Please log in again.");
  }

  if (!response.ok || !response.body) {
    let detail = "SkillGraph AI Assistant failed to respond. Please try again.";
    try {
      const errData = await response.json();
      if (errData?.detail) detail = errData.detail;
    } catch {
      // Ignore non-JSON error bodies
    }
    throw new Error(detail);
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  const processBuffer = (chunkText) => {
    buffer = (buffer + chunkText).replace(/\r\n/g, "\n");
    const parts = buffer.split("\n\n");
    buffer = parts.pop() ?? "";

    for (const part of parts) {
      const lines = part.split("\n");
      for (const line of lines) {
        if (!line.startsWith("data:")) continue;
        const jsonStr = line.slice(5).trim();
        if (!jsonStr) continue;

        let event;
        try {
          event = JSON.parse(jsonStr);
        } catch {
          continue;
        }

        if (event.type === "meta") {
          onMeta?.(event);
        } else if (event.type === "token") {
          onToken?.(event.content || "");
        } else if (event.type === "done") {
          onDone?.(event);
        } else if (event.type === "error") {
          const err = new Error(
            event.detail || "SkillGraph AI Assistant failed to respond.",
          );
          onError?.(err);
          throw err;
        }
      }
    }
  };

  while (true) {
    const { done, value } = await reader.read();
    if (done) {
      if (buffer.trim()) {
        processBuffer("\n\n");
      }
      break;
    }
    processBuffer(decoder.decode(value, { stream: true }));
  }
}

export default api;
