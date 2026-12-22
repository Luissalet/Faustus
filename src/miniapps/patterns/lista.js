// Una lista que se reutiliza: grupos, casillas, orden a mano y «empezar de nuevo» sin perder las cosas.
const GRUPOS = ['Comida', 'Cocina', 'Limpieza'];

function Acampada() {
  const cosas = useList('cosas', { order: 'manual', seed: [
    { nombre: 'Agua', grupo: 'Comida', pos: 0 }, { nombre: 'Hornillo', grupo: 'Cocina', pos: 1 }, { nombre: 'Cerillas', grupo: 'Cocina', pos: 2 }, { nombre: 'Bolsas de basura', grupo: 'Limpieza', pos: 3 }] });
  const [grupo, setGrupo] = useValue('grupo', GRUPOS[0]);
  const [solo, setSolo] = useValue('solo', false);
  const listas = cosas.filter(c => c.lista);

  async function otraVez() {
    if (await sure('¿Desmarcar todo?', { yes: 'Desmarcar' })) listas.forEach(c => cosas.update(c, { lista: false }));
  }

  return html`
    <App title="Acampada" summary=${listas.length === cosas.length && cosas.length ? 'Todo preparado' : `Faltan ${cosas.length - listas.length}`}
      actions=${html`<Button onClick=${otraVez} disabled=${!listas.length}>Empezar de nuevo</Button>`}>
      <Meter label="Preparado" value=${listas.length} max=${cosas.length || 1} active />
      <Add placeholder=${`Añadir a ${grupo}`} onAdd=${nombre => cosas.add({ nombre, grupo })}>
        <Choice label="Grupo" options=${GRUPOS} value=${grupo} onChange=${setGrupo} />
      </Add>
      <Switch label="Ver solo lo que falta" value=${solo} onChange=${setSolo} />
      ${GRUPOS.map(g => {
        const suyas = cosas.filter(c => c.grupo === g && !(solo && c.lista));
        return suyas.length > 0 && html`
          <Section title=${g} count=${suyas.length}>
            <List of=${suyas} item=${c => html`<Item title=${c.nombre} done=${c.lista} onCheck=${v => cosas.update(c, { lista: v })} onRemove=${() => cosas.remove(c)} />`} />
          </Section>`;
      })}
    </App>`;
}
run(Acampada);
