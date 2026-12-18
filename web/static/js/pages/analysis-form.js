// Analysis upload payload helpers shared by the report and test-report pages.
// They are page-level because only the two analysis pages build these bodies;
// keeping them out of the base bundle leaves startup payload for routing.

const AnalysisMode = {
    UPLOAD: 'upload',
    SAVED: 'saved',
    AI: 'ai'
};

function createFormData(mode, params = {}, files = {}) {
    const formData = new FormData();
    formData.append('mode', mode);

    for (const [key, value] of Object.entries(params)) {
        if (value !== undefined && value !== null) {
            formData.append(key, value);
        }
    }

    for (const [key, file] of Object.entries(files)) {
        if (file instanceof File) {
            formData.append(key, file);
        }
    }

    return formData;
}

window.AnalysisMode = AnalysisMode;
window.createFormData = createFormData;
