import { useCallback, useEffect, useRef, useState } from "react";
import "./Datasets.css";

const ACCEPTED_EXTENSIONS = ".csv,.xlsx,.sqlite,.db,.sqlite3,.sql";

function formatBytes(bytes) {
  if (!bytes && bytes !== 0) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export default function DatasetsManager({
  apiBaseUrl,
  onSelectForChat,
  onDatasetsChanged,
}) {
  const [uploaded, setUploaded] = useState([]);
  const [spider, setSpider] = useState([]);
  const [loadingList, setLoadingList] = useState(true);
  const [spiderSearch, setSpiderSearch] = useState("");

  const [selectedFiles, setSelectedFiles] = useState([]);
  const [datasetName, setDatasetName] = useState("");
  const [dragging, setDragging] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState("");
  const [uploadSuccess, setUploadSuccess] = useState("");

  const [inspectedDbId, setInspectedDbId] = useState(null);
  const [inspectedSchema, setInspectedSchema] = useState(null);
  const [loadingSchema, setLoadingSchema] = useState(false);
  const [activePreviewTable, setActivePreviewTable] = useState("");

  const fileInputRef = useRef(null);

  const loadDatabases = useCallback(async () => {
    setLoadingList(true);
    try {
      const resp = await fetch(`${apiBaseUrl}/api/databases`);
      if (!resp.ok) throw new Error("Could not load databases");
      const data = await resp.json();
      setUploaded(data.uploaded || []);
      setSpider(data.spider || []);
    } catch (err) {
      console.error("Failed to fetch databases:", err);
    } finally {
      setLoadingList(false);
    }
  }, [apiBaseUrl]);

  useEffect(() => {
    let active = true;
    fetch(`${apiBaseUrl}/api/databases`)
      .then((resp) => (resp.ok ? resp.json() : { uploaded: [], spider: [] }))
      .then((data) => {
        if (active) {
          setUploaded(data.uploaded || []);
          setSpider(data.spider || []);
        }
      })
      .catch((err) => console.error("Failed to fetch databases:", err))
      .finally(() => {
        if (active) setLoadingList(false);
      });
    return () => {
      active = false;
    };
  }, [apiBaseUrl]);

  const inspectDatabase = useCallback(
    async (dbId) => {
      setInspectedDbId(dbId);
      setLoadingSchema(true);
      setInspectedSchema(null);
      try {
        const resp = await fetch(
          `${apiBaseUrl}/api/datasets/${encodeURIComponent(dbId)}/schema?preview_rows=5`
        );
        const data = await resp.json();
        if (!resp.ok) throw new Error(data.detail || "Failed to load schema");
        setInspectedSchema(data.schema);
        const firstTable = data.schema?.tables?.[0] || "";
        setActivePreviewTable(firstTable);
      } catch (err) {
        console.error("Schema load error:", err);
      } finally {
        setLoadingSchema(false);
      }
    },
    [apiBaseUrl]
  );

  const handleFilesPicked = (fileList) => {
    const arr = Array.from(fileList || []);
    if (!arr.length) return;
    setSelectedFiles(arr);
    setUploadError("");
    setUploadSuccess("");
    if (!datasetName && arr[0]?.name) {
      const stem = arr[0].name.replace(/\.[^.]+$/, "");
      setDatasetName(stem);
    }
  };

  const handleDrop = (event) => {
    event.preventDefault();
    setDragging(false);
    if (event.dataTransfer?.files?.length) {
      handleFilesPicked(event.dataTransfer.files);
    }
  };

  const handleUpload = async (event) => {
    event.preventDefault();
    if (!selectedFiles.length || uploading) return;

    setUploading(true);
    setUploadError("");
    setUploadSuccess("");

    try {
      const formData = new FormData();
      selectedFiles.forEach((file) => {
        formData.append("files", file);
      });
      if (datasetName.trim()) {
        formData.append("name", datasetName.trim());
      }

      const resp = await fetch(`${apiBaseUrl}/api/datasets/upload`, {
        method: "POST",
        body: formData,
      });
      const data = await resp.json();
      if (!resp.ok) {
        throw new Error(data.detail || "Upload failed");
      }

      setUploadSuccess(
        `Imported "${data.display_name}" (${data.table_count} table${
          data.table_count !== 1 ? "s" : ""
        }, ${data.total_rows} rows).`
      );
      setSelectedFiles([]);
      setDatasetName("");
      if (fileInputRef.current) {
        fileInputRef.current.value = "";
      }

      await loadDatabases();
      if (onDatasetsChanged) onDatasetsChanged();
      if (data.db_id) {
        inspectDatabase(data.db_id);
      }
    } catch (err) {
      setUploadError(err.message || "Unable to upload dataset.");
    } finally {
      setUploading(false);
    }
  };

  const handleDelete = async (dbId, displayName) => {
    if (!window.confirm(`Delete uploaded dataset "${displayName}"?`)) return;
    try {
      const resp = await fetch(
        `${apiBaseUrl}/api/datasets/${encodeURIComponent(dbId)}`,
        { method: "DELETE" }
      );
      if (!resp.ok) {
        const data = await resp.json().catch(() => ({}));
        throw new Error(data.detail || "Failed to delete dataset");
      }
      if (inspectedDbId === dbId) {
        setInspectedDbId(null);
        setInspectedSchema(null);
      }
      await loadDatabases();
      if (onDatasetsChanged) onDatasetsChanged();
    } catch (err) {
      setUploadError(err.message || "Delete failed.");
    }
  };

  const filteredSpider = spider.filter((item) =>
    item.db_id.toLowerCase().includes(spiderSearch.trim().toLowerCase())
  );

  const previewRows =
    (inspectedSchema?.preview_rows &&
      inspectedSchema.preview_rows[activePreviewTable]) ||
    [];
  const previewColumns =
    inspectedSchema?.columns?.filter((c) => c.table === activePreviewTable) ||
    [];

  return (
    <div className="page datasets-page">
      <section className="page-intro">
        <p className="panel-kicker">CUSTOM DATASETS & SCHEMA MANAGER</p>
        <h3>Upload & Query Your Own Data</h3>
        <p>
          Upload single or multiple CSV files (as related tables), Excel
          workbooks (.xlsx), SQLite databases (.sqlite / .db), or SQL dumps
          (.sql). ClarifySQL inspects types, keys, and sample values so you can
          run full analytical SQL (WHERE, GROUP BY, HAVING, JOIN, CTEs, window
          functions).
        </p>
      </section>

      {/* UPLOAD PANEL */}
      <form className="ds-upload-card" onSubmit={handleUpload}>
        <div
          className={`ds-dropzone ${dragging ? "dragging" : ""}`}
          onDragOver={(e) => {
            e.preventDefault();
            setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={handleDrop}
          onClick={() => fileInputRef.current?.click()}
          role="button"
          tabIndex={0}
          onKeyDown={(e) => {
            if (e.key === "Enter" || e.key === " ") {
              fileInputRef.current?.click();
            }
          }}
        >
          <input
            ref={fileInputRef}
            type="file"
            multiple
            accept={ACCEPTED_EXTENSIONS}
            onChange={(e) => handleFilesPicked(e.target.files)}
            hidden
          />
          <div className="ds-drop-icon">↑</div>
          <h4>Drop dataset files here or click to browse</h4>
          <p>
            Supported: <strong>.csv</strong> (select multiple for multi-table
            joins), <strong>.xlsx</strong> (each sheet becomes a table),{" "}
            <strong>.sqlite / .db</strong>, <strong>.sql</strong>
          </p>
        </div>

        {selectedFiles.length > 0 && (
          <div className="ds-selected-files">
            {selectedFiles.map((file, idx) => (
              <span className="ds-file-chip" key={`${file.name}-${idx}`}>
                {file.name} <small>({formatBytes(file.size)})</small>
              </span>
            ))}
          </div>
        )}

        <div className="ds-upload-controls">
          <div className="ds-name-input">
            <label htmlFor="dataset-name-input">Dataset name (optional)</label>
            <input
              id="dataset-name-input"
              type="text"
              placeholder="e.g., Retail Sales 2026"
              value={datasetName}
              onChange={(e) => setDatasetName(e.target.value)}
              disabled={uploading}
            />
          </div>

          <button
            type="submit"
            className="primary-btn"
            disabled={!selectedFiles.length || uploading}
          >
            {uploading ? "Importing..." : "Import Dataset →"}
          </button>
        </div>

        {uploadError && <div className="ds-alert error">{uploadError}</div>}
        {uploadSuccess && (
          <div className="ds-alert success">{uploadSuccess}</div>
        )}
      </form>

      {/* DATASETS LIST + SCHEMA INSPECTOR */}
      <div className="ds-workspace-grid">
        <div className="ds-list-column">
          <section className="panel ds-panel">
            <div className="panel-header">
              <div>
                <p className="panel-kicker">USER DATASETS</p>
                <h4>Uploaded Databases ({uploaded.length})</h4>
              </div>
            </div>

            {loadingList ? (
              <p className="ds-muted">Loading datasets...</p>
            ) : uploaded.length === 0 ? (
              <div className="ds-empty">
                No custom datasets uploaded yet. Drop a CSV, Excel, or SQLite
                file above to get started.
              </div>
            ) : (
              <div className="ds-card-list">
                {uploaded.map((ds) => (
                  <div
                    key={ds.db_id}
                    className={`ds-item-card ${
                      inspectedDbId === ds.db_id ? "active" : ""
                    }`}
                  >
                    <div className="ds-item-main">
                      <div className="ds-item-title-row">
                        <strong>{ds.display_name || ds.db_id}</strong>
                        <span className="ds-badge uploaded">
                          {(ds.format || "sqlite").toUpperCase()}
                        </span>
                      </div>
                      <small className="ds-item-meta">
                        {ds.table_count} table{ds.table_count !== 1 ? "s" : ""} ·{" "}
                        {ds.total_rows ?? 0} rows · {formatBytes(ds.file_size_bytes)}
                      </small>
                      {ds.tables?.length > 0 && (
                        <div className="ds-table-pills">
                          {ds.tables.slice(0, 5).map((t) => (
                            <span key={t}>{t}</span>
                          ))}
                          {ds.tables.length > 5 && (
                            <span>+{ds.tables.length - 5} more</span>
                          )}
                        </div>
                      )}
                    </div>

                    <div className="ds-item-actions">
                      <button
                        type="button"
                        className="ds-btn-ghost"
                        onClick={() => inspectDatabase(ds.db_id)}
                      >
                        Schema
                      </button>
                      <button
                        type="button"
                        className="ds-btn-primary"
                        onClick={() => onSelectForChat(ds.db_id)}
                      >
                        Query →
                      </button>
                      <button
                        type="button"
                        className="ds-btn-danger"
                        onClick={() =>
                          handleDelete(ds.db_id, ds.display_name || ds.db_id)
                        }
                        title="Delete dataset"
                      >
                        ×
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </section>

          <section className="panel ds-panel">
            <div className="panel-header">
              <div>
                <p className="panel-kicker">BENCHMARK DATABASES</p>
                <h4>SPIDER Collection ({spider.length})</h4>
              </div>
            </div>

            {spider.length === 0 ? (
              <div className="ds-empty">
                SPIDER dataset is not downloaded in this environment. You can
                query any custom uploaded dataset right away, or run{" "}
                <code>python scripts/download_spider.py</code>.
              </div>
            ) : (
              <>
                <input
                  type="text"
                  className="ds-search"
                  placeholder="Filter SPIDER databases..."
                  value={spiderSearch}
                  onChange={(e) => setSpiderSearch(e.target.value)}
                />
                <div className="ds-spider-list">
                  {filteredSpider.slice(0, 40).map((db) => (
                    <div
                      key={db.db_id}
                      className={`ds-spider-row ${
                        inspectedDbId === db.db_id ? "active" : ""
                      }`}
                    >
                      <div>
                        <strong>{db.db_id}</strong>
                        <small>{db.table_count} tables</small>
                      </div>
                      <div className="ds-item-actions">
                        <button
                          type="button"
                          className="ds-btn-ghost"
                          onClick={() => inspectDatabase(db.db_id)}
                        >
                          Schema
                        </button>
                        <button
                          type="button"
                          className="ds-btn-primary"
                          onClick={() => onSelectForChat(db.db_id)}
                        >
                          Query →
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
              </>
            )}
          </section>
        </div>

        {/* RIGHT SCHEMA & SAMPLE ROWS INSPECTOR */}
        <section className="panel ds-inspector-panel">
          <div className="panel-header">
            <div>
              <p className="panel-kicker">SCHEMA & DATA PREVIEW</p>
              <h4>
                {inspectedDbId ? inspectedDbId : "Select a dataset to inspect"}
              </h4>
            </div>
            {inspectedDbId && (
              <button
                type="button"
                className="ds-btn-primary"
                onClick={() => onSelectForChat(inspectedDbId)}
              >
                Open in SQL Chat →
              </button>
            )}
          </div>

          {loadingSchema ? (
            <div className="ds-empty">Inspecting SQLite schema...</div>
          ) : !inspectedSchema ? (
            <div className="ds-empty">
              Click <strong>Schema</strong> on any uploaded or SPIDER database
              to inspect its tables, column data types, keys, and sample rows.
            </div>
          ) : (
            <div className="ds-schema-body">
              <div className="ds-table-tabs">
                {inspectedSchema.tables.map((t) => (
                  <button
                    key={t}
                    type="button"
                    className={`ds-table-tab ${
                      activePreviewTable === t ? "active" : ""
                    }`}
                    onClick={() => setActivePreviewTable(t)}
                  >
                    {t}
                    <span>{inspectedSchema.row_counts?.[t] ?? 0}</span>
                  </button>
                ))}
              </div>

              {activePreviewTable && (
                <>
                  <div className="ds-columns-grid">
                    {previewColumns.map((col) => (
                      <div key={col.column} className="ds-col-card">
                        <div className="ds-col-head">
                          <strong>{col.column}</strong>
                          <span className="ds-type-badge">{col.type}</span>
                        </div>
                        {col.samples?.length > 0 && (
                          <small className="ds-samples">
                            Samples: {col.samples.slice(0, 3).join(", ")}
                          </small>
                        )}
                      </div>
                    ))}
                  </div>

                  {inspectedSchema.foreign_keys?.length > 0 && (
                    <div className="ds-fk-box">
                      <strong>Foreign Keys</strong>
                      <div className="ds-fk-list">
                        {inspectedSchema.foreign_keys.map((fk, idx) => (
                          <span key={idx}>
                            {fk.from_table}.{fk.from_column} → {fk.to_table}.
                            {fk.to_column}
                          </span>
                        ))}
                      </div>
                    </div>
                  )}

                  {previewRows.length > 0 && (
                    <div className="ds-preview-wrap">
                      <p className="ds-preview-label">
                        Sample Rows ({activePreviewTable})
                      </p>
                      <div className="sql-table-scroll">
                        <table className="sql-result-table">
                          <thead>
                            <tr>
                              {Object.keys(previewRows[0]).map((key) => (
                                <th key={key}>{key}</th>
                              ))}
                            </tr>
                          </thead>
                          <tbody>
                            {previewRows.map((row, rIdx) => (
                              <tr key={rIdx}>
                                {Object.keys(previewRows[0]).map((key) => (
                                  <td key={key}>
                                    {row[key] === null || row[key] === undefined
                                      ? "NULL"
                                      : String(row[key])}
                                  </td>
                                ))}
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </div>
                  )}
                </>
              )}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
