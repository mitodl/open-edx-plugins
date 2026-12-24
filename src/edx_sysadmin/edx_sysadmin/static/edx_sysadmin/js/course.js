function getCourseGitDetails(button, apiUrl, gitDirectory) {
    let tds = button.parentElement.parentElement.children;
    button.disabled = true;
    $.ajax(
        {
            url: apiUrl,
            type: "GET",
            data: {
                "courseDir": gitDirectory,
            },
            success: function(result){
                tds[2].textContent = result.commit ? result.commit : "Not Found";
                tds[3].textContent = result.date ? result.date : "Not Found";
                tds[4].textContent = result.author ? result.author : "Not Found";
                button.textContent = "Update Details"
                button.disabled = false;
            },
            error: function(){
                tds[2].textContent = "Error, Try Again";
                tds[3].textContent = "Error, Try Again";
                tds[4].textContent = "Error, Try Again";
                button.disabled = false;
            },
        }
    );
}
