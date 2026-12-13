# Notas de voz en Studio · Voice notes in Studio

## Desde el móvil

1. Abre Studio en tu red y entra en la conversación que quieres continuar.
2. Pulsa **+ → Nota de voz → Grabar** y luego **Detener grabación**. Si la página no tiene acceso al micrófono, se abre el selector de audio del dispositivo. También puedes usar **Elegir audio** para importar una toma del grabador del teléfono.
3. Escucha la toma y pulsa **Transcribir**. Revisa el texto y pulsa **Añadir al borrador**. La nota se añade debajo de lo que ya habías escrito. Puedes editarla antes de pulsar **Enviar**.

**Guardada aquí** significa que la toma está en el navegador de este dispositivo, asociada al hilo. Si se corta la conexión, vuelve al mismo hilo en el mismo navegador y dirección de Studio. Pulsa **Reintentar** o **Transcribir**. Volver a abrir el chat no vuelve a subir la grabación ni envía mensajes. **Descartar** o **Añadir al borrador** elimina la toma pendiente de este dispositivo.

En incógnito, en un chat sin identificador o si el navegador no puede guardar la toma, la nota indica **Solo en esta pestaña**. En ese caso mantenla abierta en el mismo chat hasta incorporar el texto. El envío del borrador utiliza la recuperación normal del chat.

## From a phone

Open the conversation in Studio on your own network. Choose **+ → Voice note**. Record a clip or choose audio from the phone. On pages without microphone access, the recording option uses the device's audio picker. Play the clip, select **Transcribe**, then **Add to draft**. Edit the appended text and use **Send** to continue the conversation.

**Saved on this device** means the browser holds a pending clip for this conversation. After a disconnect, reopen the same chat at the same Studio address in the same browser and retry. Opening the chat never uploads or sends the note automatically. Adding the transcript or discarding the note removes the pending clip. **In this tab only** appears in incognito, in an unsaved conversation or when local storage is unavailable. Stay in that chat until the text is in your draft.

## API and MCP

Studio calls `POST /api/stt/transcribe` with multipart fields `file`, `natural=true` and `defer_cleanup=true`. This uses the configured transcription path, including the shared recognizer for local dictation, without starting a chat turn or requesting a language model rewrite. Use a server transcription provider that can accept audio files.

With MCP, call `voice_session` with `{"action":"transcribe","audio_path":"note.wav","language":"es"}`. The file path is local to the MCP process. Alternatively pass `audio_b64` with the recording in base64. Read `text` and edit it before sending. To continue a chat through MCP, use `voice_session` with `action=start` and the existing chat's `session_id`, then `action=say` with the returned `voice_session_id` and the reviewed `text`.
