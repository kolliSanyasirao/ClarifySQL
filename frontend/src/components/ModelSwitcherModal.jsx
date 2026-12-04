import { useEffect, useState } from "react";

export default function ModelSwitcherModal({
  apiBaseUrl,
  onClose,
  onModelChanged,
}) {
  const [catalog, setCatalog] = useState(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [success, setSuccess] = useState("");
  const [customUrl, setCustomUrl] = useState(
    "http://host.docker.internal:11434/v1"
  );
  const [customModel, setCustomModel] = useState("");

  useEffect(() => {
    let active = true;
    fetch(`${apiBaseUrl}/api/models`)
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (active && data) {
          setCatalog(data);
        }
      })
      .catch(() => {
        if (active) setError("Could not query available local models.");
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [apiBaseUrl]);

  const scanModels = async (extraUrl) => {
    setLoading(true);
    setError("");
    setSuccess("");
    try {
      const qs = extraUrl
        ? `?base_url=${encodeURIComponent(extraUrl.trim())}`
        : "";
      const res = await fetch(`${apiBaseUrl}/api/models${qs}`);
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Scan failed");
      setCatalog(data);
    } catch (err) {
      setError(err.message || "Unable to scan local model servers.");
    } finally {
      setLoading(false);
    }
  };

  const handleSelect = async ({ provider, base_url, model }) => {
    setSaving(true);
    setError("");
    setSuccess("");
    try {
      const res = await fetch(`${apiBaseUrl}/api/models/select`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ provider, base_url, model }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Failed to switch model");
      setSuccess(
        `Switched active model to ${data.health?.model || model} (${
          data.health?.status || "Ready"
        }).`
      );
      await scanModels();
      if (onModelChanged) onModelChanged();
    } catch (err) {
      setError(err.message || "Unable to switch model.");
    } finally {
      setSaving(false);
    }
  };

  const handleReset = async () => {
    setSaving(true);
    setError("");
    setSuccess("");
    try {
      const res = await fetch(`${apiBaseUrl}/api/models/reset`, {
        method: "POST",
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Reset failed");
      setSuccess(
        `Reset to default model (${data.health?.model || "XiYanSQL-QwenCoder-3B-2504"}).`
      );
      await scanModels();
      if (onModelChanged) onModelChanged();
    } catch (err) {
      setError(err.message || "Could not reset model.");
    } finally {
      setSaving(false);
    }
  };

  const activeModel = catalog?.active;

  return (
    <div
      className="model-modal-backdrop"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="model-modal" role="dialog" aria-modal="true">
        <div className="model-modal-header">
          <div>
            <p className="panel-kicker">LOCAL MODEL SWITCHER</p>
            <h4>Choose Active SQL Model</h4>
          </div>
          <button
            type="button"
            className="model-modal-close"
            onClick={onClose}
            aria-label="Close"
          >
            ×
          </button>
        </div>

        {activeModel && (
          <div className="model-active-box">
            <div>
              <small>ACTIVE MODEL</small>
              <strong>{activeModel.model}</strong>
              <span>
                {activeModel.provider === "gemini"
                  ? "Gemini API"
                  : activeModel.base_url}
              </span>
            </div>
            {activeModel.is_custom_override && (
              <button
                type="button"
                className="ds-btn-ghost"
                disabled={saving}
                onClick={handleReset}
              >
                Reset Default
              </button>
            )}
          </div>
        )}

        <div className="model-section-head">
          <strong>Detected Local Models</strong>
          <button
            type="button"
            className="sql-mini-btn"
            disabled={loading}
            onClick={() => scanModels()}
          >
            {loading ? "Scanning..." : "↻ Refresh"}
          </button>
        </div>

        {loading && !catalog ? (
          <div className="ds-empty">
            Scanning bundled llama.cpp, Ollama, and LM Studio...
          </div>
        ) : (catalog?.models || []).length === 0 ? (
          <div className="ds-empty">
            No running local OpenAI-compatible servers found. Start the bundled
            Docker model, Ollama, or LM Studio and click Refresh.
          </div>
        ) : (
          <div className="model-list">
            {(catalog?.models || []).map((item, idx) => {
              const isSelected =
                activeModel?.provider !== "gemini" &&
                activeModel?.model === item.id &&
                activeModel?.base_url === item.base_url;
              return (
                <div
                  key={`${item.base_url}-${item.id}-${idx}`}
                  className={`model-item ${isSelected ? "selected" : ""}`}
                >
                  <div className="model-item-info">
                    <strong>{item.id}</strong>
                    <small>
                      {item.source} · {item.base_url}
                    </small>
                  </div>
                  {isSelected ? (
                    <span className="ds-badge uploaded">ACTIVE</span>
                  ) : (
                    <button
                      type="button"
                      className="ds-btn-primary"
                      disabled={saving}
                      onClick={() =>
                        handleSelect({
                          provider: "local",
                          base_url: item.base_url,
                          model: item.id,
                        })
                      }
                    >
                      Use Model
                    </button>
                  )}
                </div>
              );
            })}
          </div>
        )}

        {catalog?.gemini_configured && (
          <div className="model-section-block">
            <div className="model-item">
              <div className="model-item-info">
                <strong>{catalog.gemini_model}</strong>
                <small>Cloud fallback · Gemini API</small>
              </div>
              {activeModel?.provider === "gemini" ? (
                <span className="ds-badge uploaded">ACTIVE</span>
              ) : (
                <button
                  type="button"
                  className="ds-btn-ghost"
                  disabled={saving}
                  onClick={() =>
                    handleSelect({
                      provider: "gemini",
                      model: catalog.gemini_model,
                    })
                  }
                >
                  Use Gemini
                </button>
              )}
            </div>
          </div>
        )}

        <div className="model-custom-box">
          <strong>Connect Any Local Server (Ollama / LM Studio / vLLM / llama.cpp)</strong>
          <div className="model-custom-row">
            <input
              type="text"
              placeholder="http://host.docker.internal:11434/v1"
              value={customUrl}
              onChange={(e) => setCustomUrl(e.target.value)}
            />
            <button
              type="button"
              className="ds-btn-ghost"
              disabled={loading || !customUrl.trim()}
              onClick={() => scanModels(customUrl)}
            >
              Scan URL
            </button>
          </div>
          <div className="model-custom-row">
            <input
              type="text"
              placeholder="Model ID (e.g., qwen2.5-coder:3b, sqlcoder, llama3.2)"
              value={customModel}
              onChange={(e) => setCustomModel(e.target.value)}
            />
            <button
              type="button"
              className="ds-btn-primary"
              disabled={saving || !customUrl.trim() || !customModel.trim()}
              onClick={() =>
                handleSelect({
                  provider: "local",
                  base_url: customUrl.trim(),
                  model: customModel.trim(),
                })
              }
            >
              Connect
            </button>
          </div>
          <small className="model-hint">
            Tip: Inside Docker, use <code>host.docker.internal</code> to reach
            Ollama (<code>:11434/v1</code>) or LM Studio (<code>:1234/v1</code>)
            running on your laptop.
          </small>
        </div>

        {error && <div className="ds-alert error">{error}</div>}
        {success && <div className="ds-alert success">{success}</div>}
      </div>
    </div>
  );
}
