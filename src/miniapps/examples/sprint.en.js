function Sprints() {
  const sprints = useList('sprints', { order: 'newest' });
  const [minutos, setMinutos] = useValue('minutos', 25);
  const [porApuntar, setPorApuntar] = useValue('por-apuntar', null);
  const reloj = useTimer('sprint', { minutes: minutos, text: 'Sprint over: write down the words', onEnd: () => setPorApuntar(minutos) });
  const hoy = sprints.filter(s => sameDay(s.at));
  const palabras = sum(hoy, 'palabras');
  const dias = lastDays(14).map(d => ({ label: day(d, 'week').slice(0, 1).toUpperCase(), value: sum(sprints.filter(s => sameDay(s.at, d)), 'palabras'), on: d === today() }));
  const mejor = sortBy(dias, 'value', true)[0].value;
  const contar = n => `${num(n)} ${n === 1 ? 'word' : 'words'}`;

  return html`
    <App title="Sprints" summary=${palabras ? `${contar(palabras)} today` : 'Nothing yet today'}>
      <Big value=${num(palabras)} label="words today" detail=${hoy.length ? `in ${plural(hoy.length, 'sprint', 'sprints')}` : ''} />
      ${porApuntar ? html`
        <Section title="How many came out">
          <Form inline save="Write down" fields=${[{ name: 'palabras', label: 'Words', type: 'number', min: 0, step: 1, required: true }]}
            onSave=${o => { sprints.add({ palabras: o.palabras, minutos: porApuntar }); setPorApuntar(null); reloj.reset(); }} onCancel=${() => { setPorApuntar(null); reloj.reset(); }} />
        </Section>` : html`
        <Clock of=${reloj} />
        <Row between>
          <Choice label="Minutes" options=${[15, 25, 45].map(m => ({ value: m, label: `${m} min` }))} value=${minutos} onChange=${setMinutos} />
          <Button quiet icon="pen-line" onClick=${() => { const hechos = Math.round(reloj.elapsed / 60); reloj.pause(); setPorApuntar(hechos || minutos); }}>Write down now</Button>
        </Row>`}
      <Section title="Every day" detail=${mejor ? `best, ${num(mejor)}` : ''}><Chart data=${dias} height=${150} /></Section>
      <Section title="Sprints" count=${sprints.length}>
        <List of=${sprints} limit=${12} empty="The first one is noted here when it ends" item=${s => html`
          <Item title=${contar(s.palabras)} detail=${when(s.at)} after=${dur(s.minutos * 60)} onRemove=${() => sprints.remove(s)} />`} />
      </Section>
    </App>`;
}
run(Sprints);
