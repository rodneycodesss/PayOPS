const API_BASE = '/api/v1';

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
    this.name = 'ApiError';
  }
}

const SKIP_REFRESH_PREFIXES = [
  '/auth/login',
  '/auth/register',
  '/auth/verify-email-link',
  '/auth/magic-link',
  '/auth/demo-login',
  '/auth/refresh',
];

async function extractErrorMessage(response: Response): Promise<string> {
  const errorData = await response.json().catch(() => null);
  if (!errorData || !errorData.detail) {
    return `HTTP ${response.status}`;
  }
  if (typeof errorData.detail === 'string') {
    return errorData.detail;
  }
  if (Array.isArray(errorData.detail)) {
    return errorData.detail
      .map((item: any) => {
        if (typeof item === 'string') return item;
        const field = Array.isArray(item?.loc) ? item.loc[item.loc.length - 1] : '';
        const msg = item?.msg || 'Invalid value';
        return field ? `${field}: ${msg}` : msg;
      })
      .join('; ');
  }
  return `HTTP ${response.status}`;
}

export async function apiRequest<T>(
  endpoint: string,
  options: RequestInit = {}
): Promise<T> {
  const token = localStorage.getItem('access_token');
  const headers = new Headers(options.headers || {});

  if (!headers.has('Content-Type') && !(options.body instanceof FormData)) {
    headers.set('Content-Type', 'application/json');
  }

  if (token && !headers.has('Authorization')) {
    headers.set('Authorization', `Bearer ${token}`);
  }

  const response = await fetch(`${API_BASE}${endpoint}`, {
    ...options,
    headers,
  });

  const shouldSkipRefresh = SKIP_REFRESH_PREFIXES.some((prefix) => endpoint.startsWith(prefix));

  if (response.status === 401 && !shouldSkipRefresh) {
    const refreshToken = localStorage.getItem('refresh_token');
    if (refreshToken) {
      try {
        const refreshRes = await fetch(`${API_BASE}/auth/refresh`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ refresh_token: refreshToken }),
        });
        if (refreshRes.ok) {
          const data = await refreshRes.json();
          localStorage.setItem('access_token', data.access_token);
          localStorage.setItem('refresh_token', data.refresh_token);
          headers.set('Authorization', `Bearer ${data.access_token}`);
          const retryRes = await fetch(`${API_BASE}${endpoint}`, {
            ...options,
            headers,
          });
          if (!retryRes.ok) {
            throw new ApiError(retryRes.status, await extractErrorMessage(retryRes));
          }
          return retryRes.json();
        }
      } catch (err) {
        if (err instanceof ApiError) throw err;
        localStorage.removeItem('access_token');
        localStorage.removeItem('refresh_token');
      }
    }
  }

  if (!response.ok) {
    throw new ApiError(response.status, await extractErrorMessage(response));
  }

  return response.json();
}

export async function apiDownload(endpoint: string, fallbackFilename: string): Promise<void> {
  const token = localStorage.getItem('access_token');
  const headers = new Headers();
  if (token) {
    headers.set('Authorization', `Bearer ${token}`);
  }

  let response = await fetch(`${API_BASE}${endpoint}`, { headers });
  if (response.status === 401) {
    const refreshToken = localStorage.getItem('refresh_token');
    if (refreshToken) {
      const refreshRes = await fetch(`${API_BASE}/auth/refresh`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ refresh_token: refreshToken }),
      });
      if (refreshRes.ok) {
        const data = await refreshRes.json();
        localStorage.setItem('access_token', data.access_token);
        localStorage.setItem('refresh_token', data.refresh_token);
        headers.set('Authorization', `Bearer ${data.access_token}`);
        response = await fetch(`${API_BASE}${endpoint}`, { headers });
      }
    }
  }

  if (!response.ok) {
    throw new ApiError(response.status, await extractErrorMessage(response));
  }

  const blob = await response.blob();
  const disp = response.headers.get('Content-Disposition') || '';
  const match = disp.match(/filename="?([^"]+)"?/i);
  const filename = match ? match[1] : fallbackFilename;

  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}
