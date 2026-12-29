
import axios from "axios";

const defaultApiBaseUrl = import.meta.env.DEV
    ? "/api"
    : "https://writewise-ai-1-5miq.onrender.com/api";

const configuredApiBaseUrl =
    import.meta.env.VITE_API_BASE_URL || defaultApiBaseUrl;

const apiBaseUrl = configuredApiBaseUrl.replace(/\/+$/, "");

const normalizedApiBaseUrl = /\/api$/i.test(apiBaseUrl)
    ? apiBaseUrl
    : `${apiBaseUrl}/api`;

// Allow enough time for Render's free instance to wake up.
export const AI_REQUEST_TIMEOUT_MS = 120000;

// One configured Axios instance: every backend call goes through here.
const client = axios.create({
    baseURL: normalizedApiBaseUrl,
    timeout: AI_REQUEST_TIMEOUT_MS,
    headers: { "Content-Type": "application/json" },
});

export const getHealth = async () => {
    const { data } = await client.get("/health");
    return data;
};

export const analyzeWriting = async (text, context = "General") => {
    const { data } = await client.post(
        "/analyze",
        { text, context },
        { timeout: AI_REQUEST_TIMEOUT_MS }
    );
    return data;
};

export const improveWriting = async (text, tone, context = "General") => {
    const { data } = await client.post(
        "/improve",
        { text, tone, context },
        { timeout: AI_REQUEST_TIMEOUT_MS }
    );
    return data;
};

export const saveWritingAnalysis = async (
    text,
    analysis,
    recommendations
) => {
    const { data } = await client.post(
        "/history",
        { text, analysis, recommendations }
    );
    return data;
};

export const getWritingHistory = async () => {
    const { data } = await client.get("/history");
    return data;
};

export const getSavedAnalysis = async (id) => {
    const { data } = await client.get(
        `/history/${encodeURIComponent(id)}`
    );
    return data;
};

export const deleteSavedAnalysis = async (id) => {
    const { data } = await client.delete(
        `/history/${encodeURIComponent(id)}`
    );
    return data;
};

export const uploadWritingFile = async (file) => {
    const formData = new FormData();
    formData.append("file", file);

    const { data } = await client.post("/upload", formData, {
        timeout: AI_REQUEST_TIMEOUT_MS,
    });

    return data;
};

export default client;
