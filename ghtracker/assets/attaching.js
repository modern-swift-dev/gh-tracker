// Images and videos that you add to a box where you write: picked, pasted or dropped, uploaded one after the other, and
// each written there as Markdown once GitHub has it. writing.js dresses the boxes.
const attaching = (() => {
  const ACCEPT = ".png,.jpg,.jpeg,.gif,.webp,.svg,.mp4,.mov,.webm";
  const STILL = "A file is still being uploaded. Wait until it’s done.";
  const NO_REPOSITORY = "Choose a repository first: files belong to one.";

  const uploads = new Map(); // What is on its way, by the textarea it is for.
  const isUploading = (area) => uploads.has(area);
  // The box is gone, or what was written there is: what is on its way to it is forgotten.
  const drop = (area) => {
    const upload = uploads.get(area);
    if (!upload) return;
    upload.isDropped = true;
    upload.line.textContent = "";
    uploads.delete(area);
  };
  // Resolves once nothing is on its way.
  const settled = async () => {
    while (uploads.size) await Promise.all([...uploads.values()].map(({ done }) => done));
  };
  // Whether what these boxes hold can't be sent yet, as a file is on its way there: `refusal` then says so.
  const holds = (refusal, ...areas) => {
    if (!areas.some(isUploading)) return false;
    refusal.textContent = STILL;
    refusal.hidden = false;
    settled().then(() => refusal.textContent === STILL && (refusal.hidden = true));
    return true;
  };
  addEventListener("beforeunload", (event) => uploads.size && event.preventDefault());

  const isOfFiles = (event) => event.dataTransfer.types.includes("Files");
  // Elsewhere on a page with boxes, a file that is dropped doesn't take the page's place.
  for (const type of ["dragover", "drop"]) {
    document.addEventListener(type, (event) => {
      if (event.defaultPrevented || !isOfFiles(event) || !document.querySelector(".writing")) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = "none";
    });
  }

  // A pasted picture has no name, or one that says nothing: it gets the date and time.
  const named = (file) => {
    if (file.name && !/^image\.\w+$/i.test(file.name)) return file;
    const now = new Date();
    const two = (number) => String(number).padStart(2, "0");
    const date = [now.getFullYear(), two(now.getMonth() + 1), two(now.getDate()), two(now.getHours()), two(now.getMinutes()), two(now.getSeconds())].join("-");
    const extension = file.type.split("/")[1]?.split("+")[0] || "png";
    return new File([file], `image-${date}.${extension}`, { type: file.type });
  };

  // Whether what is pasted is files: text can come with a picture of it, and files copied in Finder with their names.
  const isPasteOfFiles = (text, files) => {
    const names = [...files].map(({ name }) => name.normalize());
    return names.length > 0 && text.split(/[\r\n]+/).every((line) => !line || names.includes(line.normalize()));
  };

  let picker = null; // Kept until the next one, so that it isn't collected while it is open.
  const pick = (add) => {
    picker = Object.assign(document.createElement("input"), { type: "file", multiple: true, accept: ACCEPT });
    picker.addEventListener("change", ({ target }) => add([...target.files]));
    picker.click();
  };

  // Takes the files pasted in `area` or dropped on its `box`. `repo` says which repository they are for, empty when none
  // is picked yet, `aim` puts the cursor in the box and `insert` writes there. Returns what opens the file picker.
  const setUp = (box, area, { repo, aim, insert }) => {
    const line = Object.assign(document.createElement("p"), { className: "attaching", role: "status" });
    box.append(line);
    const say = (lines, isFailure = false) => {
      line.textContent = lines.join("\n");
      line.classList.toggle("failed", isFailure);
    };

    const send = async (upload) => {
      const failures = [];
      for (let at = 0; at < upload.files.length; at++) { // More can be added meanwhile.
        const { file, repository } = upload.files[at];
        const count = upload.files.length > 1 ? ` (${at + 1} of ${upload.files.length})` : "";
        say([...failures, `Uploading ${file.name}…${count}`]);
        const answer = await server.upload(`/upload?${new URLSearchParams({ repo: repository, name: file.name })}`, file).catch(() => ({ error: server.SILENT }));
        // A box that is read only for a moment takes it after that.
        while (!upload.isDropped && (area.readOnly || area.disabled)) await new Promise((later) => setTimeout(later, 100));
        if (upload.isDropped) return;
        if (answer.ok) insert(answer.markdown, answer.isBlock);
        else failures.push(`${file.name}: ${answer.error}`);
      }
      uploads.delete(area);
      say(failures, true);
    };
    const add = (files) => {
      if (!files.length || area.readOnly || area.disabled) return;
      const repository = repo();
      if (!repository) return say([NO_REPOSITORY], true);
      const added = files.map((file) => ({ file, repository }));
      if (isUploading(area)) return void uploads.get(area).files.push(...added);
      const upload = { files: added, line, isDropped: false };
      uploads.set(area, upload);
      upload.done = send(upload);
    };

    area.addEventListener("input", () => isUploading(area) || say([])); // Why one wasn't added goes once you write.
    area.addEventListener("paste", (event) => {
      const { files } = event.clipboardData;
      if (!isPasteOfFiles(event.clipboardData.getData("text/plain"), files)) return;
      event.preventDefault();
      add([...files].map(named));
    });
    box.addEventListener("dragover", (event) => {
      if (!isOfFiles(event)) return;
      event.preventDefault();
      const takes = !area.readOnly && !area.disabled;
      event.dataTransfer.dropEffect = takes ? "copy" : "none";
      box.classList.toggle("dragging", takes);
    });
    box.addEventListener("dragleave", (event) => box.contains(event.relatedTarget) || box.classList.remove("dragging"));
    box.addEventListener("drop", (event) => {
      if (!isOfFiles(event)) return;
      event.preventDefault();
      box.classList.remove("dragging");
      aim();
      add([...event.dataTransfer.files]);
    });
    return () => pick(add);
  };

  return { setUp, isUploading, drop, settled, holds };
})();
