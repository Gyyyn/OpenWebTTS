/**
 * Call the API to generate a chunk of text using a selected TTS engine and voice.
 * It is recommended to be careful with this function and audio chunking, as it is
 * async, and it's easy to mess up the audio queue.
 * @param {string} textChunk Text to generate.
 * @param {string} [lang] ISO language code.
 * @param {string} engine Available engines: gemini, piper, kokoro, kitten, coqui.
 * @param {string} voice This must be previously adquired from the API.
 * @returns 
 */
export async function generateSpeech(textChunk, lang='en', engine, voice) {

    if (!textChunk) return false;
    if (!voice) return false;

    let apiKey = null;

    try {
        const requestBody = { engine, lang, voice, text: textChunk };

        if (engine === 'openrouter') {
            apiKey = localStorage.getItem('openrouterApiKey');
            const model = localStorage.getItem('openrouterModel');
            if (model) requestBody.model = model;
        } else if (engine === 'phonon') {
            const hfToken = localStorage.getItem('hfToken');
            if (hfToken) requestBody.hf_token = hfToken;
        }

        console.debug('Generating request: ', requestBody);        

        if (apiKey) requestBody.api_key = apiKey;

        const response = await fetch('/api/synthesize', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
            },
            body: JSON.stringify(requestBody),
        });

        if (!response.ok) {
            const errorData = await response.json();
            throw new Error(errorData.detail || 'Failed to generate speech.');
        }

        const data = await response.json();

        if (data.status === 'generating') {
            // Poll the audio URL until it's ready and its size has stabilized
            return new Promise((resolve) => {
                let lastSize = null;
                let polling = false;
                const poll = setInterval(async () => {
                    if (polling) return;
                    polling = true;
                    try {
                        const headResponse = await fetch(data.audio_url, {
                            method: 'HEAD',
                            cache: 'no-store',
                        });
                        if (headResponse.status === 200) {
                            const contentLength = parseInt(headResponse.headers.get('Content-Length') || '0', 10);
                            if (contentLength > 0 && contentLength === lastSize) {
                                clearInterval(poll);
                                resolve(data.audio_url);
                                return;
                            }
                            lastSize = contentLength > 0 ? contentLength : null;
                        }
                    } catch (error) {
                        // Network error, keep polling, but log it for debugging
                        console.warn('Polling for audio file, network error:', error);
                    } finally {
                        polling = false;
                    }
                }, 2000);
            });
        } else {
            return data.audio_url;
        }

    } catch (error) {
        console.error('Error generating speech:', error);
        return false;
    }
}