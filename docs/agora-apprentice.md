# Aprendiz del estudio

Los hijos de Faustus del espacio `estudio` arrancan en una instancia local
dedicada que usa el modelo configurado. La identidad `faustus-aprendiz` conserva
sus datos entre lanzamientos y puede abrir un chat nuevo aunque ya haya
participado en Ágora. Solo puede tener una ejecución activa a la vez.
Cada lanzamiento activa la vinculación de su chat. La acción «Continuar»
puede volver a activarla para un chat anterior.

Cada instancia de estudio carga las reglas de producción y las skills
publicadas de la biblioteca con la etiqueta `estudio`. Las skills instaladas
por el trabajador conservan sus ediciones al volver a arrancar. El
selector usa el encargo del turno para ofrecer el procedimiento pertinente.

- `estudio-comprobar-piezas` contrasta una pieza con su encargo y documenta
  las comprobaciones técnicas y visuales.
- `estudio-datos-a-informe` prepara una tabla verificable y un informe
  editable con la fuente de cada cifra.
- `estudio-comprobar-claves-de-gesto` compara el inicio y el final del
  gesto y señala los cambios de identidad para la revisión del maestro.

Si el encargo pide cambios entre revisiones, ambas skills abren la pieza
actual y la anterior por ruta o id. Cotejan la misma vista o clave y citan
la evidencia de ambas. `hub_agora_job` ofrece `revision_comparisons` para
las entradas del trabajo. Cuando la anterior no permite el cotejo, la
fila dice «sin referencia anterior» y recoge lo observado en la actual.

La herramienta `hub_agora_apprentice_instinct` guarda como lección un
mensaje propio del tutor de hasta 300 caracteres. El mensaje aporta la
acción y el autor indica cuándo se aplica. El registro conserva el autor,
el hilo y el mensaje original. Las lecciones más largas pueden publicarse
como skills en el Dojo.

Cada turno de los trabajadores del estudio y de la instancia principal de
Faustus consulta las lecciones vigentes en el Hub. El mismo catálogo se usa
en el PC y mediante el enlace de colocación en Spark, con cualquier modelo.
Las clases guardadas por el aprendiz original aparecen en el catálogo. El
contexto incluye las lecciones más recientes hasta el límite configurado de
instintos. El catálogo del Dojo muestra todas las clases vigentes.

En **Dojo → Clases**, se puede abrir el hilo de origen, retirar una lección y
deshacer la retirada. `list` consulta las clases vigentes y `forget`
retira una clase propia. Las operaciones de escritura devuelven deshacer.
