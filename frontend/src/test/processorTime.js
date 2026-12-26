// Records the processor time of each test in the JSON report, for the limit in
// scripts/check_vitest_duration.py. Elapsed time on a shared test machine
// depends on other runs; the work a test does is its own. Used by the web app
// and the Excel add-in, so it takes the hooks from the globals of each runner.
// A Node release without threadCpuUsage records nothing; the limit then reads
// elapsed time.
const processorMs = () => {
  const { user, system } = process.threadCpuUsage();
  return (user + system) / 1000;
};

if (process.threadCpuUsage) {
  beforeEach(({ task }) => {
    const started = processorMs();
    return () => {
      task.meta.processorMs = processorMs() - started;
    };
  });
}
