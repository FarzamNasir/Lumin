// Starts Lumin's GitHub jobs on time. GitHub's own schedules can be hours late.
// It runs on Cloudflare at minutes 13 and 43 of every hour. Setup: see README.md.

const REPO = "FarzamNasir/Lumin";

function jobFor(time) {
  if (time.getUTCMinutes() >= 30) return "delivery.yml"; // every hour
  return time.getUTCHours() % 3 === 0 ? "newsroom.yml" : null; // every three hours
}

async function github(env, method, path, body) {
  const response = await fetch(`https://api.github.com/repos/${REPO}/actions/workflows/${path}`, {
    method,
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "lumin-timer",
    },
    body: body && JSON.stringify(body),
  });
  // A failure shows up in the Worker's log on Cloudflare.
  if (!response.ok) throw new Error(`GitHub answered ${response.status} to ${method} ${path}`);
}

export default {
  async scheduled(controller, env) {
    const job = jobFor(new Date(controller.scheduledTime));
    if (!job) return;
    // GitHub switches scheduled jobs off after 60 days without a commit. This undoes that.
    await github(env, "PUT", `${job}/enable`);
    await github(env, "POST", `${job}/dispatches`, { ref: "main" });
  },
};
