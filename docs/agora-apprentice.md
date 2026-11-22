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

La herramienta `hub_agora_apprentice_instinct` guarda un mensaje propio del
tutor como un instinto. El mensaje aporta la acción y el autor indica
cuándo se aplica. El registro conserva el autor, el hilo y el mensaje
original. La acción `forget` deshace la incorporación. Las reglas del
aprendiz incorporan esos instintos en sus chats con cualquier modelo
disponible para su identidad.
