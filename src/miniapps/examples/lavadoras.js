const TIPOS = ['Blanca', 'Color', 'Oscura'];

function Lavadoras() {
  const lavadoras = useList('lavadoras', { order: 'newest' });
  const ultima = lavadoras[0];
  const semana = lavadoras.filter(l => sameWeek(l.at)).length;
  const mes = lavadoras.filter(l => sameMonth(l.at)).length;
  const meses = range(6).map(i => addMonths(now(), i - 5));

  return html`
    <App title="Lavadoras" summary=${plural(semana, 'lavadora', 'lavadoras') + ' esta semana'}>
      <Big value=${semana} label="esta semana" detail=${`${mes} este mes`} />
      <Row>${TIPOS.map(t => html`<Button big icon="plus" onClick=${() => lavadoras.add({ tipo: t })}>${t}</Button>`)}</Row>
      ${ultima && html`<Text quiet>La última, ${ultima.tipo.toLowerCase()}, ${ago(ultima.at)}</Text>`}
      <Section title="Por meses">
        <Chart height=${140} data=${meses.map(m => ({ label: day(m, 'month').slice(0, 3), value: lavadoras.filter(l => monthKey(l.at) === m).length, on: m === monthKey() }))} />
      </Section>
      <Section title="Apuntadas" count=${lavadoras.length}>
        <List of=${lavadoras} limit=${15} empty="Todavía no has puesto ninguna" item=${l => html`<Item title=${l.tipo} detail=${when(l.at)} onRemove=${() => lavadoras.remove(l)} />`} />
      </Section>
    </App>`;
}
run(Lavadoras);
