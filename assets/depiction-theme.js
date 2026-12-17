(function () {
    var match = navigator.userAgent.match(/OS (\d+)[_.]/);
    var legacy = match && parseInt(match[1], 10) < 7;
    var file = legacy ? "ios6.min.css" : "ios7.min.css";
    document.write('<link rel="stylesheet" href="../../assets/' + file + '">');
})();
