function Puntos() {
  const jugadores = useList('jugadores');
  const rondas = useList('rondas');
  const [gana, setGana] = useValue('gana', 'mas');
  const total = j => sum(rondas, r => Number(r[j.id]) || 0);
  const orden = sortBy(jugadores, total, gana === 'mas');
  const primero = orden[0];
  const empate = orden.length > 1 && total(orden[0]) === total(orden[1]);
  const va = !rondas.length || !primero ? '' : empate ? 'Empate' : primero.nombre;

  const anotar = async () => {
    const r = await askFor(`Ronda ${rondas.length + 1}`, jugadores.map(j => ({ name: j.id, label: j.nombre, type: 'number', step: 1 })));
    if (r) rondas.add(r);
  };
  const otra = async () => {
    if (await sure('¿Empezar otra partida?', { detail: 'Se borran las rondas y se quedan los jugadores.', yes: 'Empezar' })) rondas.clear(true);
  };

  return html`
    <App title="Puntos" summary=${va ? (empate ? `Empate a ${total(primero)}` : `${va} va ganando con ${total(primero)}`) : 'Sin partida en marcha'}
      actions=${html`<Button small disabled=${!rondas.length} onClick=${otra}>Otra partida</Button>`}>
      ${va && html`<Big value=${va} label=${empate ? `a ${total(primero)} puntos` : 'va ganando'} detail=${orden.map(j => `${j.nombre} ${total(j)}`).join(', ')} />`}
      ${jugadores.length > 1 ? html`
        <Table of=${rondas} empty="Anota la primera ronda" columns=${[
          { key: 'n', label: 'Ronda', get: r => rondas.findIndex(x => x.id === r.id) + 1, width: 70 },
          ...jugadores.map(j => ({ key: j.id, label: j.nombre, type: 'number', total: true }))]} />
        <Row><Button main big icon="plus" keys="n" onClick=${anotar}>Anotar ronda</Button></Row>` : null}
      <Section title="Jugadores" count=${jugadores.length} fold=${rondas.length > 0}>
        <List of=${jugadores} empty="Añade a los que jugáis" item=${j => html`<Item title=${j.nombre} after=${total(j)} on=${!empate && !!va && j.id === primero.id}
          onEdit=${async () => { const r = await askFor('Jugador', [{ name: 'nombre', label: 'Nombre', required: true }], { value: j }); if (r) jugadores.update(j, r); }}
          onRemove=${() => jugadores.remove(j)} />`} />
        <Add placeholder="Nombre" onAdd=${nombre => jugadores.add({ nombre })} />
        <Choice label="Gana quien tenga" options=${[{ value: 'mas', label: 'Más puntos' }, { value: 'menos', label: 'Menos' }]} value=${gana} onChange=${setGana} />
      </Section>
    </App>`;
}
run(Puntos);
