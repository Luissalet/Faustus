const TIPOS = [['Blanca', 'Whites'], ['Color', 'Colours'], ['Oscura', 'Darks']];
const nombre = tipo => (TIPOS.find(t => t[0] === tipo) || [tipo, tipo])[1];

function Lavadoras() {
  const lavadoras = useList('lavadoras', { order: 'newest' });
  const ultima = lavadoras[0];
  const semana = lavadoras.filter(l => sameWeek(l.at)).length;
  const mes = lavadoras.filter(l => sameMonth(l.at)).length;
  const meses = range(6).map(i => addMonths(now(), i - 5));

  return html`
    <App title="Laundry" summary=${plural(semana, 'load', 'loads') + ' this week'}>
      <Big value=${semana} label="this week" detail=${`${mes} this month`} />
      <Row>${TIPOS.map(t => html`<Button big icon="plus" onClick=${() => lavadoras.add({ tipo: t[0] })}>${t[1]}</Button>`)}</Row>
      ${ultima && html`<Text quiet>Last one, ${nombre(ultima.tipo).toLowerCase()}, ${ago(ultima.at)}</Text>`}
      <Section title="By month">
        <Chart height=${140} data=${meses.map(m => ({ label: day(m, 'month').slice(0, 3), value: lavadoras.filter(l => monthKey(l.at) === m).length, on: m === monthKey() }))} />
      </Section>
      <Section title="Noted" count=${lavadoras.length}>
        <List of=${lavadoras} limit=${15} empty="No loads yet" item=${l => html`<Item title=${nombre(l.tipo)} detail=${when(l.at)} onRemove=${() => lavadoras.remove(l)} />`} />
      </Section>
    </App>`;
}
run(Lavadoras);
