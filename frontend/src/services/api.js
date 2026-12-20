// src/services/api.js

const API_URL = import.meta.env.VITE_API_URL || '';

// Helper to get token
const getToken = () => localStorage.getItem('token');

// Helper for authenticated requests
export async function fetchWithAuth(endpoint, options = {}) {
  const token = getToken();
  const headers = {
    'Content-Type': 'application/json',
    ...options.headers,
  };

  if (token) {
    headers['Authorization'] = `Bearer ${token}`;
  }

  const response = await fetch(`${API_URL}${endpoint}`, {
    ...options,
    headers,
  });

  if (response.status === 401) {
    // Handle unauthorized (e.g., token expired)
    localStorage.removeItem('token');
    window.location.href = '/login';
    throw new Error('Unauthorized');
  }

  return response;
}

export async function login(username, password) {
  const formData = new URLSearchParams();
  formData.append('username', username);
  formData.append('password', password);

  const response = await fetch(`${API_URL}/api/token`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/x-www-form-urlencoded',
    },
    body: formData,
  });

  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    throw new Error(errorData.detail || 'Login failed');
  }
  return response.json();
}

export async function register(username, password) {
  const response = await fetch(`${API_URL}/api/users`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({ username, password }),
  });

  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    throw new Error(errorData.detail || 'Registration failed');
  }
  return response.json();
}

export async function fetchProjects() {
  const response = await fetchWithAuth('/api/projects');
  if (!response.ok) {
    throw new Error('Failed to fetch projects');
  }
  return response.json();
}

export async function createProject(projectData) {
  const response = await fetchWithAuth('/api/projects', {
    method: 'POST',
    body: JSON.stringify(projectData),
  });
  if (!response.ok) {
    throw new Error('Failed to create project');
  }
  return response.json();
}

export async function deleteProject(projectId) {
  const response = await fetchWithAuth(`/api/projects/${projectId}`, {
    method: 'DELETE',
  });
  
  if (!response.ok) {
    throw new Error('Failed to delete project');
  }
  return true; // No content returned usually
}

export async function updateSourceConfig(projectId, config) {
  const response = await fetchWithAuth(`/api/projects/${projectId}/source`, {
    method: 'PUT',
    body: JSON.stringify(config),
  });
  
  if (!response.ok) {
    throw new Error('Failed to update source config');
  }
  return response.json();
}

export async function updateBuildConfig(projectId, config) {
  const response = await fetchWithAuth(`/api/projects/${projectId}/build-config`, {
    method: 'PUT',
    body: JSON.stringify(config),
  });
  
  if (!response.ok) {
    throw new Error('Failed to update build config');
  }
  return response.json();
}

export async function fetchProjectFiles(projectId) {
  const response = await fetchWithAuth(`/api/projects/${projectId}/files`);
  if (!response.ok) {
    throw new Error('Failed to fetch project files');
  }
  return response.json();
}

export async function browseProjectFiles(projectId, path) {
  const response = await fetchWithAuth(`/api/projects/${projectId}/files/browse`, {
    method: 'POST',
    body: JSON.stringify({ path }),
  });
  if (!response.ok) {
    throw new Error('Failed to browse project files');
  }
  return response.json();
}

export async function testConnection(host, username, password, path, sshKey) {
  const response = await fetchWithAuth('/api/source/connect', {
    method: 'POST',
    body: JSON.stringify({ host, username, password, path, ssh_key: sshKey }),
  });
  
  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    throw new Error(errorData.detail || 'Connection failed');
  }
  return response.json();
}

export async function browsePath(host, username, password, path, sshKey) {
  const response = await fetchWithAuth('/api/source/browse', {
    method: 'POST',
    body: JSON.stringify({ host, username, password, path, ssh_key: sshKey }),
  });
  
  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    throw new Error(errorData.detail || 'Failed to browse path');
  }
  return response.json();
}



export async function startBuild(projectId, changelogMessage = null) {
  const body = { project_id: projectId };
  if (changelogMessage) body.changelog_message = changelogMessage;
  const response = await fetchWithAuth('/api/build/start', {
    method: 'POST',
    body: JSON.stringify(body),
  });
  
  if (!response.ok) {
    throw new Error('Failed to start build');
  }
  return response.json();
}

export async function startGroupBuild(groupId) {
  const response = await fetchWithAuth(`/api/project-groups/${groupId}/build`, {
    method: 'POST',
  });

  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(body.detail || 'Failed to start group build');
  }
  return response.json();
}

export async function deleteBuild(buildId) {
  const response = await fetchWithAuth(`/api/builds/${buildId}`, {
    method: 'DELETE',
  });

  if (!response.ok) {
    throw new Error('Failed to delete build');
  }
  return true;
}

export async function cancelBuild(buildId) {
  const response = await fetchWithAuth(`/api/builds/${buildId}/cancel`, {
    method: 'POST',
  });
  if (!response.ok) {
    throw new Error('Failed to cancel build');
  }
  return true;
}

export async function fetchDistributions() {
  const response = await fetchWithAuth('/api/info/distributions');
  if (!response.ok) {
    throw new Error('Failed to fetch distributions');
  }
  return response.json();
}

export async function validateSpec(specContent) {
  const res = await fetchWithAuth('/api/build/validate', {
      method: 'POST',
      body: JSON.stringify({ content: specContent })
  });
  
  if (!res.ok) throw new Error('Validation failed');
  return res.json();
}

export async function addDistribution(id, name, dist_suffix) {
  const response = await fetchWithAuth('/api/info/distributions', {
    method: 'POST',
    body: JSON.stringify({ id, name, dist_suffix }),
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.detail || 'Failed to add distribution');
  }
  return response.json();
}

export async function deleteDistribution(id) {
  const response = await fetchWithAuth(`/api/info/distributions/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  });
  if (!response.ok) {
    throw new Error('Failed to delete distribution');
  }
  return true;
}

export async function updateProjectGroups(projectId, groupIds) {
  const response = await fetchWithAuth(`/api/projects/${projectId}/groups`, {
    method: 'PUT',
    body: JSON.stringify({ group_ids: groupIds }),
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.detail || 'Failed to update project groups');
  }
  return response.json();
}

export async function fetchProjectGroups() {
  const response = await fetchWithAuth('/api/project-groups');
  if (!response.ok) {
    throw new Error('Failed to fetch project groups');
  }
  return response.json();
}

export async function createProjectGroup(name) {
  const response = await fetchWithAuth('/api/project-groups', {
    method: 'POST',
    body: JSON.stringify({ name }),
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.detail || 'Failed to create project group');
  }
  return response.json();
}

export async function updateProjectGroup(id, name) {
  const response = await fetchWithAuth(`/api/project-groups/${id}`, {
    method: 'PUT',
    body: JSON.stringify({ name }),
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.detail || 'Failed to update project group');
  }
  return response.json();
}

export async function deleteProjectGroup(id) {
  const response = await fetchWithAuth(`/api/project-groups/${id}`, {
    method: 'DELETE',
  });
  if (!response.ok) {
    throw new Error('Failed to delete project group');
  }
  return true;
}

export async function reorderProjectGroups(groupIds) {
  const response = await fetchWithAuth('/api/project-groups/reorder', {
    method: 'PUT',
    body: JSON.stringify({ group_ids: groupIds }),
  });
  if (!response.ok) {
    throw new Error('Failed to reorder project groups');
  }
  return true;
}

export async function reorderProjects(projectIds) {
  const response = await fetchWithAuth('/api/projects/reorder', {
    method: 'PUT',
    body: JSON.stringify({ project_ids: projectIds }),
  });
  if (!response.ok) {
    throw new Error('Failed to reorder projects');
  }
  return true;
}

export async function updateProjectDetails(projectId, details) {
  const response = await fetchWithAuth(`/api/projects/${projectId}`, {
    method: 'PUT',
    body: JSON.stringify(details),
  });
  
  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    throw new Error(errorData.detail || 'Failed to update project');
  }
  return response.json();
}

// Repositories
export async function fetchRepositories() {
  const response = await fetchWithAuth('/api/repositories');
  if (!response.ok) throw new Error('Failed to fetch repositories');
  return response.json();
}

export async function createRepository(data) {
  const response = await fetchWithAuth('/api/repositories', {
    method: 'POST',
    body: JSON.stringify(data),
  });
  if (!response.ok) throw new Error('Failed to create repository');
  return response.json();
}

export async function updateRepository(id, data) {
  const response = await fetchWithAuth(`/api/repositories/${id}`, {
    method: 'PUT',
    body: JSON.stringify(data),
  });
  if (!response.ok) throw new Error('Failed to update repository');
  return response.json();
}

export async function deleteRepository(id) {
  const response = await fetchWithAuth(`/api/repositories/${id}`, {
    method: 'DELETE',
  });
  if (!response.ok) throw new Error('Failed to delete repository');
  return true;
}

// Project Deployment Targets
export async function fetchProjectTargets(projectId) {
  const response = await fetchWithAuth(`/api/projects/${projectId}/targets`);
  if (!response.ok) throw new Error('Failed to fetch targets');
  return response.json();
}

export async function createProjectTarget(projectId, data) {
  const response = await fetchWithAuth(`/api/projects/${projectId}/targets`, {
    method: 'POST',
    body: JSON.stringify(data),
  });
  if (!response.ok) throw new Error('Failed to add target');
  return response.json();
}

export async function deleteProjectTarget(projectId, targetId) {
  const response = await fetchWithAuth(`/api/projects/${projectId}/targets/${targetId}`, {
    method: 'DELETE',
  });
  if (!response.ok) throw new Error('Failed to delete target');
  return true;
}

// Deploy Trigger
export async function deployBuild(projectId, buildId, targetId) {
  const response = await fetchWithAuth(`/api/projects/${projectId}/deploy/${buildId}`, {
    method: 'POST',
    body: JSON.stringify({ target_id: targetId }),
  });
  if (!response.ok) throw new Error('Failed to start deployment');
  return response.json();
}

export async function fetchProjectDeployments(projectId) {
  const response = await fetchWithAuth(`/api/projects/${projectId}/deployments`);
  if (!response.ok) throw new Error('Failed to fetch deployments');
  return response.json();
}

// Check if registration is allowed (public endpoint)
export async function checkRegistrationAllowed() {
  const response = await fetch(`${API_URL}/api/settings/registration`);
  if (!response.ok) throw new Error('Failed to check registration status');
  return response.json();
}

// Admin: Get all users
export async function fetchUsers() {
  const response = await fetchWithAuth('/api/admin/users');
  if (!response.ok) throw new Error('Failed to fetch users');
  return response.json();
}

// Admin: Update user
export async function updateUser(userId, data) {
  const response = await fetchWithAuth(`/api/admin/users/${userId}`, {
    method: 'PUT',
    body: JSON.stringify(data),
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.detail || 'Failed to update user');
  }
  return response.json();
}

// Admin: Get settings
export async function fetchAdminSettings() {
  const response = await fetchWithAuth('/api/admin/settings');
  if (!response.ok) throw new Error('Failed to fetch settings');
  return response.json();
}

// Admin: Update settings
export async function updateAdminSettings(settings) {
  const response = await fetchWithAuth('/api/admin/settings', {
    method: 'PUT',
    body: JSON.stringify(settings),
  });
  if (!response.ok) throw new Error('Failed to update settings');
  return response.json();
}

// Get current user info
export async function fetchCurrentUser() {
  const response = await fetchWithAuth('/api/users/me');
  if (!response.ok) throw new Error('Failed to fetch user info');
  return response.json();
}

// LDAP settings (admin only)
export async function fetchLdapSettings() {
  const response = await fetchWithAuth('/api/admin/ldap');
  if (!response.ok) throw new Error('Failed to fetch LDAP settings');
  return response.json();
}

export async function updateLdapSettings(data) {
  const response = await fetchWithAuth('/api/admin/ldap', {
    method: 'PUT',
    body: JSON.stringify(data),
  });
  if (!response.ok) throw new Error('Failed to save LDAP settings');
  return response.json();
}

export async function testLdapConnection(data) {
  const response = await fetchWithAuth('/api/admin/ldap/test', {
    method: 'POST',
    body: JSON.stringify(data),
  });
  if (!response.ok) throw new Error('Failed to test LDAP connection');
  return response.json();
}

// Clone a project
export async function cloneProject(projectId, newName) {
  const response = await fetchWithAuth(`/api/projects/${projectId}/clone`, {
    method: 'POST',
    body: JSON.stringify({ name: newName }),
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.detail || 'Failed to clone project');
  }
  return response.json();
}

export async function runPrefetchScript(projectId) {
  const response = await fetchWithAuth(`/api/projects/${projectId}/run-prefetch`, {
    method: 'POST',
  });
  if (!response.ok) {
    const err = await response.json().catch(() => ({}));
    throw new Error(err.detail || 'Failed to run script');
  }
  return response.json();
}

// ── Release Groups ───────────────────────────────────────────────────────────

export async function getReleaseGroups() {
  const r = await fetchWithAuth('/api/release-groups');
  if (!r.ok) throw new Error('Failed to fetch release groups');
  return r.json();
}

export async function createReleaseGroup(data) {
  const r = await fetchWithAuth('/api/release-groups', {
    method: 'POST',
    body: JSON.stringify(data),
  });
  if (!r.ok) { const e = await r.json().catch(() => ({})); throw new Error(e.detail || 'Failed to create release group'); }
  return r.json();
}

export async function updateReleaseGroup(id, data) {
  const r = await fetchWithAuth(`/api/release-groups/${id}`, {
    method: 'PUT',
    body: JSON.stringify(data),
  });
  if (!r.ok) { const e = await r.json().catch(() => ({})); throw new Error(e.detail || 'Failed to update release group'); }
  return r.json();
}

export async function deleteReleaseGroup(id) {
  const r = await fetchWithAuth(`/api/release-groups/${id}`, { method: 'DELETE' });
  if (!r.ok) { const e = await r.json().catch(() => ({})); throw new Error(e.detail || 'Failed to delete release group'); }
}

export async function getReleases(groupId, channel) {
  const qs = channel ? `?channel=${channel}` : '';
  const r = await fetchWithAuth(`/api/release-groups/${groupId}/releases${qs}`);
  if (!r.ok) throw new Error('Failed to fetch releases');
  return r.json();
}

export async function createRelease(groupId, buildIds = {}, changelogMessage = '') {
  const r = await fetchWithAuth(`/api/release-groups/${groupId}/releases`, {
    method: 'POST',
    body: JSON.stringify({ build_ids: buildIds, changelog_message: changelogMessage }),
  });
  if (!r.ok) { const e = await r.json().catch(() => ({})); throw new Error(e.detail || 'Failed to create release'); }
  return r.json();
}

export async function promoteRelease(releaseId) {
  const r = await fetchWithAuth(`/api/releases/${releaseId}/promote`, { method: 'POST' });
  if (!r.ok) { const e = await r.json().catch(() => ({})); throw new Error(e.detail || 'Failed to promote release'); }
  return r.json();
}

export async function revertRelease(releaseId) {
  const r = await fetchWithAuth(`/api/releases/${releaseId}/revert`, { method: 'POST' });
  if (!r.ok) { const e = await r.json().catch(() => ({})); throw new Error(e.detail || 'Failed to revert release'); }
  return r.json();
}

export async function deleteRelease(releaseId) {
  const r = await fetchWithAuth(`/api/releases/${releaseId}`, { method: 'DELETE' });
  if (!r.ok) { const e = await r.json().catch(() => ({})); throw new Error(e.detail || 'Failed to delete release'); }
}
