// Un contador de riegos por planta: sumar con un toque, ver la semana y corregir lo apuntado.
const PLANTAS = ['Ficus', 'Albahaca', 'Cactus'];

function Riegos() {
  const riegos = useList('riegos', { order: 'newest' });
  const semana = riegos.filter(r => sameWeek(r.at));
  const porDia = lastDays(14).map(d => ({ label: day(d, 'short').slice(0, 2), value: riegos.filter(r => sameDay(r.at, d)).length, on: d === today() }));

  return html`
    <App title="Riegos" summary=${plural(semana.length, 'riego', 'riegos') + ' esta semana'}>
      <Row between top>
        <Big value=${semana.length} label="esta semana" detail=${riegos[0] ? `Último: ${riegos[0].planta}, ${ago(riegos[0].at)}` : ''} />
        <Row>${PLANTAS.map(p => html`<Button big icon="plus" onClick=${() => riegos.add({ planta: p })}>${p}</Button>`)}</Row>
      </Row>
      <Section title="Últimas dos semanas"><Chart data=${porDia} height=${120} /></Section>
      <Section title="Apuntados" count=${riegos.length}>
        <List of=${riegos} limit=${20} empty="Todavía no has regado nada" item=${r => html`
          <Item title=${r.planta} detail=${when(r.at)} onRemove=${() => riegos.remove(r)} />`} />
      </Section>
    </App>`;
}
run(Riegos);
