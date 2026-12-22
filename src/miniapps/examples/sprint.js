function Sprints() {
  const sprints = useList('sprints', { order: 'newest' });
  const [minutos, setMinutos] = useValue('minutos', 25);
  const [porApuntar, setPorApuntar] = useValue('por-apuntar', null);
  const reloj = useTimer('sprint', { minutes: minutos, text: 'Fin del sprint: apunta las palabras', onEnd: () => setPorApuntar(minutos) });
  const hoy = sprints.filter(s => sameDay(s.at));
  const palabras = sum(hoy, 'palabras');
  const dias = lastDays(14).map(d => ({ label: day(d, 'week').slice(0, 1).toUpperCase(), value: sum(sprints.filter(s => sameDay(s.at, d)), 'palabras'), on: d === today() }));
  const mejor = sortBy(dias, 'value', true)[0].value;
  const contar = n => `${num(n)} ${n === 1 ? 'palabra' : 'palabras'}`;

  return html`
    <App title="Sprints" summary=${palabras ? `${contar(palabras)} hoy` : 'Hoy aún nada'}>
      <Big value=${num(palabras)} label="palabras hoy" detail=${hoy.length ? `en ${plural(hoy.length, 'sprint', 'sprints')}` : ''} />
      ${porApuntar ? html`
        <Section title="Cuántas han salido">
          <Form inline save="Apuntar" fields=${[{ name: 'palabras', label: 'Palabras', type: 'number', min: 0, step: 1, required: true }]}
            onSave=${o => { sprints.add({ palabras: o.palabras, minutos: porApuntar }); setPorApuntar(null); reloj.reset(); }} onCancel=${() => { setPorApuntar(null); reloj.reset(); }} />
        </Section>` : html`
        <Clock of=${reloj} />
        <Row between>
          <Choice label="Minutos" options=${[15, 25, 45].map(m => ({ value: m, label: `${m} min` }))} value=${minutos} onChange=${setMinutos} />
          <Button quiet icon="pen-line" onClick=${() => { const hechos = Math.round(reloj.elapsed / 60); reloj.pause(); setPorApuntar(hechos || minutos); }}>Apuntar ya</Button>
        </Row>`}
      <Section title="Cada día" detail=${mejor ? `el mejor, ${num(mejor)}` : ''}><Chart data=${dias} height=${150} /></Section>
      <Section title="Sprints" count=${sprints.length}>
        <List of=${sprints} limit=${12} empty="Al acabar el primero se apunta aquí" item=${s => html`
          <Item title=${contar(s.palabras)} detail=${when(s.at)} after=${dur(s.minutos * 60)} onRemove=${() => sprints.remove(s)} />`} />
      </Section>
    </App>`;
}
run(Sprints);
