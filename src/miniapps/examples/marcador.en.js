function Puntos() {
  const jugadores = useList('jugadores');
  const rondas = useList('rondas');
  const [gana, setGana] = useValue('gana', 'mas');
  const total = j => sum(rondas, r => Number(r[j.id]) || 0);
  const orden = sortBy(jugadores, total, gana === 'mas');
  const primero = orden[0];
  const empate = orden.length > 1 && total(orden[0]) === total(orden[1]);
  const va = !rondas.length || !primero ? '' : empate ? 'Tie' : primero.nombre;

  const anotar = async () => {
    const r = await askFor(`Round ${rondas.length + 1}`, jugadores.map(j => ({ name: j.id, label: j.nombre, type: 'number', step: 1 })));
    if (r) rondas.add(r);
  };
  const otra = async () => {
    if (await sure('Start another game?', { detail: 'The rounds are deleted and the players stay.', yes: 'Start' })) rondas.clear(true);
  };

  return html`
    <App title="Score" summary=${va ? (empate ? `Tied at ${total(primero)}` : `${va} leads with ${total(primero)}`) : 'No game in play'}
      actions=${html`<Button small disabled=${!rondas.length} onClick=${otra}>Another game</Button>`}>
      ${va && html`<Big value=${va} label=${empate ? `at ${total(primero)} points` : 'in the lead'} detail=${orden.map(j => `${j.nombre} ${total(j)}`).join(', ')} />`}
      ${jugadores.length > 1 ? html`
        <Table of=${rondas} empty="Write down the first round" columns=${[
          { key: 'n', label: 'Round', get: r => rondas.findIndex(x => x.id === r.id) + 1, width: 70 },
          ...jugadores.map(j => ({ key: j.id, label: j.nombre, type: 'number', total: true }))]} />
        <Row><Button main big icon="plus" keys="n" onClick=${anotar}>Add a round</Button></Row>` : null}
      <Section title="Players" count=${jugadores.length} fold=${rondas.length > 0}>
        <List of=${jugadores} empty="Add who is playing" item=${j => html`<Item title=${j.nombre} after=${total(j)} on=${!empate && !!va && j.id === primero.id}
          onEdit=${async () => { const r = await askFor('Player', [{ name: 'nombre', label: 'Name', required: true }], { value: j }); if (r) jugadores.update(j, r); }}
          onRemove=${() => jugadores.remove(j)} />`} />
        <Add placeholder="Name" onAdd=${nombre => jugadores.add({ nombre })} />
        <Choice label="Who wins" options=${[{ value: 'mas', label: 'Most points' }, { value: 'menos', label: 'Fewest' }]} value=${gana} onChange=${setGana} />
      </Section>
    </App>`;
}
run(Puntos);
