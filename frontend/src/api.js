/**
 * QVF Decoder â€” API Client
 * Handles all communication with the Flask backend
 */

const API_BASE = '/api';

export const api = {
  /**
   * Upload a QVF file
   * @param {File} file - The QVF file to upload
   * @param {string} sessionId - Optional session ID
   * @returns {Promise<Object>} Upload result with graph data
   */
  async uploadFile(file, sessionId = null) {
    const formData = new FormData();
    formData.append('file', file);
    if (sessionId) {
      formData.append('session_id', sessionId);
    }

    const res = await fetch(`${API_BASE}/upload`, {
      method: 'POST',
      body: formData,
    });

    if (!res.ok) {
      const err = await res.json();
      throw new Error(err.error || 'Upload failed');
    }

    return res.json();
  },

  /**
   * Get full data model for a session
   * @param {string} sessionId
   * @returns {Promise<Object>} Full model data
   */
  async getModel(sessionId) {
    const res = await fetch(`${API_BASE}/model/${sessionId}`);
    if (!res.ok) {
      const err = await res.json();
      throw new Error(err.error || 'Failed to load model');
    }
    return res.json();
  },

  /**
   * Regenerate SQL and description from edits
   * @param {string} sessionId
   * @param {string} editedSql
   * @param {string} editedText
   * @returns {Promise<Object>} Regenerated output
   */
  async regenerate(sessionId, editedSql, editedText, triggerMigration = false, regeneratedSql = '', regeneratedText = '', dialect = 'dbt') {
    const res = await fetch(`${API_BASE}/regenerate`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ 
        sessionId, 
        editedSql, 
        editedText,
        triggerMigration,
        regeneratedSql,
        regeneratedText,
        dialect
      }),
    });

    if (!res.ok) {
      const err = await res.json();
      throw new Error(err.error || 'Regeneration failed');
    }

    return res.json();
  },

  async getRegenerationStatus(jobId) {
    const res = await fetch(`${API_BASE}/regenerate/status/${jobId}`);
    if (!res.ok) {
      const err = await res.json();
      throw new Error(err.error || 'Failed to load regeneration status');
    }
    return res.json();
  },

  async explain(sessionId, code) {
    const res = await fetch(`${API_BASE}/explain`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ sessionId, code }),
    });
    if (!res.ok) throw new Error('Failed to explain code');
    return res.json();
  },

  /**
   * Send a natural-language refinement instruction for the current SQL draft.
   * @param {string} sessionId
   * @param {string} message  - e.g. "add a filter for active customers only"
   * @param {string} currentSql
   * @param {string} currentDesc
   * @param {string} dialect
   */
  async chat(sessionId, message, currentSql = '', currentDesc = '', dialect = 'dbt') {
    const res = await fetch(`${API_BASE}/chat`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ sessionId, message, currentSql, currentDesc, dialect }),
    });
    const payload = await res.json();
    if (!res.ok) throw new Error(payload.error || 'Chat refinement failed');
    return payload;
  },

  async testDbtCloudConnection(config) {
    const res = await fetch(`${API_BASE}/dbt-cloud/test`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(config),
    });
    const payload = await res.json();
    if (!res.ok) throw new Error(payload.error || 'Failed to connect to dbt Cloud');
    return payload;
  },

  async runDbtCloudJob(config) {
    const res = await fetch(`${API_BASE}/dbt-cloud/run`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(config),
    });
    const payload = await res.json();
    if (!res.ok) throw new Error(payload.error || 'Failed to trigger dbt Cloud job');
    return payload;
  },

  async getDbtCloudRunStatus(config) {
    const res = await fetch(`${API_BASE}/dbt-cloud/status`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(config),
    });
    const payload = await res.json();
    if (!res.ok) throw new Error(payload.error || 'Failed to load dbt Cloud run status');
    return payload;
  },

  /**
   * Clear all data for a fresh start
   */
  async reset() {
    const res = await fetch(`${API_BASE}/reset`, { method: 'POST' });
    if (!res.ok) throw new Error('Failed to reset session');
    return res.json();
  },
};

