"use client";

import React from "react";

export default function GlobalError({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  return (
    <html lang="en">
      <body
        style={{
          margin: 0,
          background: "#f6f5f0",
          color: "#142c2c",
          fontFamily: "'Segoe UI', Arial, sans-serif",
          minHeight: "100vh",
          display: "grid",
          placeItems: "center",
          padding: 24,
        }}
      >
        <div
          style={{
            maxWidth: 520,
            width: "100%",
            border: "1px solid #d9dfd8",
            background: "#fffefa",
            borderRadius: 16,
            padding: 28,
            display: "grid",
            gap: 12,
          }}
          role="alert"
        >
          <strong style={{ fontSize: 11, letterSpacing: "0.16em", color: "#164d47" }}>
            BREATHE APPLICATION RECOVERY
          </strong>
          <h1 style={{ fontSize: 28, margin: 0, fontWeight: 500 }}>
            Unable to load the BREATHE workspace
          </h1>
          <p style={{ fontSize: 13, color: "#5d6d6b", lineHeight: 1.55, margin: 0 }}>
            {error?.message || "A critical application error occurred."}
          </p>
          <div style={{ marginTop: 8 }}>
            <button
              type="button"
              onClick={() => reset()}
              style={{
                padding: "10px 18px",
                borderRadius: 10,
                border: "1px solid #23695f",
                background: "#23695f",
                color: "#ffffff",
                fontWeight: 700,
                fontSize: 13,
                cursor: "pointer",
              }}
            >
              Reload workspace
            </button>
          </div>
        </div>
      </body>
    </html>
  );
}
