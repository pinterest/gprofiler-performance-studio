{
    /*
     * Copyright (C) 2023 Intel Corporation
     *
     * Licensed under the Apache License, Version 2.0 (the "License");
     * you may not use this file except in compliance with the License.
     * You may obtain a copy of the License at
     *
     *    http://www.apache.org/licenses/LICENSE-2.0
     *
     * Unless required by applicable law or agreed to in writing, software
     * distributed under the License is distributed on an "AS IS" BASIS,
     * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
     * See the License for the specific language governing permissions and
     * limitations under the License.
     */
}

import queryString from 'query-string';

import { DATA_URLS } from '../../api/urls';
import { errorMessage } from './opportunityLogic.mjs';

// Like useFetchWithRequest, but a refusal keeps the reason the backend gave: "reload, the evidence
// is newer" is what the reader has to see, not "Conflict".
const request = async (url, options = {}) => {
    const response = await fetch(url, {
        ...options,
        headers: { Accept: 'application/json', ...(options.body ? { 'Content-Type': 'application/json' } : {}) },
    });
    let body = null;
    try {
        body = await response.json();
    } catch (e) {
        body = null;
    }
    if (!response.ok) {
        const error = new Error(errorMessage(body, response.status));
        error.code = response.status;
        throw error;
    }
    return body;
};

const BASE = DATA_URLS.OPPORTUNITIES;
const one = (id) => `${BASE}/${encodeURIComponent(id)}`;

export const getView = (view, owner) =>
    request(`${BASE}?${queryString.stringify({ view, owner: owner || undefined })}`);
export const getSettings = () => request(`${BASE}/settings`);
export const getRules = () => request(`${BASE}/rules`);
export const getOpportunity = (id) => request(one(id));

// action: priority | verdict | decline
export const postAction = (id, action, body) =>
    request(`${one(id)}/${action}`, { method: 'POST', body: JSON.stringify(body) });
