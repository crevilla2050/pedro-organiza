import { useState } from "react";

const API_BASE = import.meta.env.VITE_API_BASE || "http://127.0.0.1:8000";

export default function ApplyStep({ onCancel }) {
  const [roots, setRoots] = useState("");
  const [archive, setArchive] = useState("");
  const [quarantine, setQuarantine] = useState("");
  const [preset, setPreset] = useState("");
  const [preview, setPreview] = useState(null);
  const [approved, setApproved] = useState(false);
  const [deleteConfirmation, setDeleteConfirmation] = useState("");
  const [result, setResult] = useState(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  function changed(setter, value) {
    setter(value);
    setPreview(null);
    setApproved(false);
    setDeleteConfirmation("");
    setResult(null);
  }

  function requestBody() {
    return {
      roots: roots.split("\n").map((root) => root.trim()).filter(Boolean),
      archive_root: archive.trim() || null,
      quarantine_root: quarantine.trim() || null,
      export_preset: preset.trim() || null,
    };
  }

  async function request(path, body) {
    setLoading(true);
    setError("");
    try {
      const response = await fetch(`${API_BASE}${path}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || "Request failed");
      return data;
    } catch (err) {
      setError(err.message);
      return null;
    } finally {
      setLoading(false);
    }
  }

  async function runPreview() {
    setApproved(false);
    setDeleteConfirmation("");
    setResult(null);
    setPreview(await request("/execution/preview", requestBody()));
  }

  async function runApply() {
    if (!preview || !approved) return;
    const hasDelete = preview.plan.actions.some((item) => item.delete_mode === "permanent");
    if (hasDelete && deleteConfirmation !== "DELETE") return;
    const data = await request("/execution/apply", {
      ...requestBody(),
      approval_hash: preview.plan_hash,
      delete_authorization: hasDelete ? preview.plan_hash : null,
      delete_confirmation: hasDelete ? deleteConfirmation : null,
    });
    if (data) {
      setResult(data);
      setPreview(null);
      setApproved(false);
    }
  }

  const hasDelete = preview?.plan.actions.some((item) => item.delete_mode === "permanent");
  return (
    <div className="apply-step" style={{ padding: 20 }}>
      <h2>Review and apply operations</h2>
      <label>Authorized roots, one absolute path per line<br />
        <textarea value={roots} onChange={(e) => changed(setRoots, e.target.value)} rows={3} />
      </label><br />
      <label>Archive root (optional) <input value={archive} onChange={(e) => changed(setArchive, e.target.value)} /></label><br />
      <label>Quarantine root (optional) <input value={quarantine} onChange={(e) => changed(setQuarantine, e.target.value)} /></label><br />
      <label>Export preset path (optional) <input value={preset} onChange={(e) => changed(setPreset, e.target.value)} /></label>
      <p>Provide an export preset to preview a library export; otherwise Pedro reviews pending actions.</p>
      <button onClick={runPreview} disabled={loading}>Preview</button>{" "}
      <button onClick={onCancel} disabled={loading}>Back</button>
      {error && <p role="alert">{error}</p>}
      {preview && <section>
        <h3>Planned operations</h3>
        <p>Approval hash: <code>{preview.plan_hash}</code></p>
        <pre>{JSON.stringify(preview.plan.actions, null, 2)}</pre>
        <label><input type="checkbox" checked={approved} onChange={(e) => setApproved(e.target.checked)} /> I approve this exact plan.</label>
        {hasDelete && <p><label>Permanent deletion is irreversible. Type DELETE: <input value={deleteConfirmation} onChange={(e) => setDeleteConfirmation(e.target.value)} /></label></p>}
        <p><button onClick={runApply} disabled={loading || !approved || (hasDelete && deleteConfirmation !== "DELETE")}>Apply approved plan</button></p>
      </section>}
      {result && <section><h3>Execution results</h3><pre>{JSON.stringify(result.counts, null, 2)}</pre><pre>{JSON.stringify(result, null, 2)}</pre></section>}
    </div>
  );
}
