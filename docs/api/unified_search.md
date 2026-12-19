# Búsqueda en todo

Pulsa **Ctrl+K** o **Cmd+K** y escribe al menos dos caracteres. La paleta busca al dejar de escribir durante 250 ms. Puedes filtrar por fuente, usar un comando como `/documentos faro` y limitar las fechas de los mensajes de chat.

Si una fuente falla, se muestran los resultados de las demás y el nombre de la fuente que no respondió. **Reintentar** conserva la consulta y sus filtros. Cuando falla la petición completa, la paleta mantiene los accesos de navegación. Cambiar el texto, las fuentes o las fechas descarta la respuesta anterior.

## Notas y listas

Con `/notas ruta azul` puedes encontrar una nota titulada «Ruta del norte» que tenga «Llegar al faro azul» entre sus pasos. Se buscan todas las palabras en cualquier orden entre el título, la etiqueta, el texto y los elementos de la lista, incluidos los completados. El fragmento muestra un elemento coincidente aunque la nota también tenga una descripción larga. Las notas archivadas quedan fuera de la búsqueda. Al elegir el resultado se abre la nota.

## Galería

En **Biblioteca → Imágenes** y en la paleta puedes combinar palabras del nombre de archivo, el pie de foto, el prompt y las etiquetas manuales o de IA. Por ejemplo, `/galería faro_oeste azul` encuentra una foto llamada `faro_oeste.png` con la etiqueta «azul». Los caracteres `%` y `_` se buscan literalmente. Hasta 32 palabras se pueden escribir en cualquier orden. Si pegas un texto más largo se busca como una frase.

Con `/galería azul` puedes abrir la imagen elegida aunque aún no aparezca en la cuadrícula. Si está fuera de la página cargada o de los filtros, el visor la abre por separado, sin recorrer el resto de páginas. Al cerrarlo se mantienen los filtros y la posición en la galería. Si el enlace ya no está disponible, puedes reintentar o cerrarlo.

## API y MCP

`GET /api/search/all?q=faro&types=documents,chats&limit=6` consulta documentos y chats. El límite se aplica a cada fuente. Los parámetros opcionales `after` y `before` acotan los mensajes de chat por fecha ISO.

En el servidor MCP `unified_search`, `search_sources` enumera las fuentes y `search_everything` recibe `q`, una lista opcional `types`, `limit`, `after` y `before`. Ambas herramientas son de lectura. El ámbito de cuenta se configura con `ODYSSEUS_MCP_SEARCH_OWNER` o el argumento `owner`.

La respuesta incluye los resultados ordenados en `results`, el recuento por fuente en `counts`, los fallos por fuente en `errors` y el tiempo total en `elapsed_ms`. Comprueba `errors` antes de interpretar una lista vacía. Cada resultado contiene una dirección de Studio en `url`.
