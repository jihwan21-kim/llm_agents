for (const button of document.querySelectorAll("button")) {
  button.onclick = () => {
    document.body.dataset.clicked = button.textContent;
    document.querySelector("#help").textContent = "Select the next category in the terminal.";
    document.querySelectorAll("button").forEach(item => item.disabled = true);
  };
}
