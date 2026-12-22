// Puntos por rondas para varios jugadores, con el líder a la vista y una partida nueva cuando haga falta.
function Marcador() {
  const jugadores = useList('jugadores', { seed: [{ nombre: 'Jugador 1' }, { nombre: 'Jugador 2' }] });
  const rondas = useList('rondas');
  const [puntos, setPuntos] = useState({});
  const [meta, setMeta] = useValue('meta', 100);
  const total = j => sum(rondas, r => r.puntos[j.id]);
  const orden = sortBy(jugadores, total, true);
  const lider = rondas.length ? orden[0] : null;

  function cerrarRonda() {
    rondas.add({ puntos });
    setPuntos({});
  }
  async function nueva() {
    if (await sure('¿Empezar otra partida?', { detail: 'Se borran las rondas. Los jugadores se quedan.', yes: 'Empezar' })) rondas.clear(true);
  }
  async function cambiar(j) {
    const r = await askFor('Jugador', [{ name: 'nombre', label: 'Nombre', required: true }], { value: j });
    if (r) jugadores.update(j, r);
  }

  return html`
    <App title="Marcador" summary=${lider ? `${lider.nombre} va ganando con ${total(lider)}` : 'Sin partida en marcha'}
      actions=${html`<Button onClick=${nueva} disabled=${!rondas.length}>Partida nueva</Button>`}>
      <List of=${jugadores} item=${j => html`
        <Item title=${j.nombre} detail=${total(j) >= meta ? 'Ha llegado a la meta' : `Le faltan ${meta - total(j)}`} on=${lider && j.id === lider.id}
          after=${html`<Row nowrap><Big value=${total(j)} size=${28} /><Stepper label=${j.nombre} value=${puntos[j.id] || 0} onChange=${v => setPuntos({ ...puntos, [j.id]: v })} /></Row>`}
          onEdit=${() => cambiar(j)} onRemove=${jugadores.length > 1 ? () => jugadores.remove(j) : null} />`} />
      <Row>
        <Button main big disabled=${!Object.values(puntos).some(Boolean)} onClick=${cerrarRonda}>Cerrar ronda ${rondas.length + 1}</Button>
        <Button icon="plus" onClick=${() => jugadores.add({ nombre: `Jugador ${jugadores.length + 1}` })}>Jugador</Button>
      </Row>
      <Section title="Rondas" count=${rondas.length} fold>
        <List of=${[...rondas].reverse()} empty="Aún no hay rondas" item=${(r, i) => html`
          <Item title=${`Ronda ${rondas.length - i}`} detail=${jugadores.map(j => `${j.nombre} ${r.puntos[j.id] || 0}`).join(', ')} onRemove=${() => rondas.remove(r)} />`} />
      </Section>
      <Field label="Se gana con" type="number" min=${1} value=${meta} onChange=${v => setMeta(v || 100)} unit="puntos" />
    </App>`;
}
run(Marcador);
